"""Platform adapter for sealed, multi-profile PyTorch checkpoints.

Center reads bounded JSON only. Tensor conversion runs in the training container,
on copies. The original entry point still checks the seal and restores its state.
"""
import ast
import hashlib
import json
from pathlib import Path
import re
import shutil
import zipfile


CAPABILITY = 'profile-checkpoint-v1'
HARNESS = ['/workspace/code/.expman/runtime/harness.py', 'run', '--manifest',
           '/workspace/code/.expman/harness.json', '--source', '/workspace/code/project']


def eligible(spec):
    return (spec.get('backend') == 'docker' and spec.get('resume_supported') is False
            and spec.get('command', [])[1:] == HARNESS and spec.get('project_bundle_id')
            and all(spec.get('params', {}).get(k) for k in ('arm', 'domain', 'expected_gpu')))


def _metadata(archive, name, limit=1024 * 1024):
    info = archive.getinfo(name)
    if info.file_size > limit:
        raise ValueError('Metadata too large')
    return json.loads(archive.read(info))


def _reads_training_state(code):
    if not all(word in code for word in (b'latest.pt', b'progress.json', b'best_model', b'load_state_dict')):
        return False
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return False
    for branch in ast.walk(tree):
        if not isinstance(branch, ast.If) or ast.unparse(branch.test) != 'latest.exists()':
            continue
        calls = [n for statement in branch.body for n in ast.walk(statement) if isinstance(n, ast.Call)]
        if not any(ast.unparse(c.func) == 'torch.load' and c.args and ast.unparse(c.args[0]) == 'latest'
                   for c in calls):
            continue
        fields = {(c.func.attr, c.args[0].slice.value) for c in calls if isinstance(c.func, ast.Attribute)
                  and c.args and isinstance(c.args[0], ast.Subscript) and isinstance(c.args[0].slice, ast.Constant)}
        if {('load_state_dict', 'model'), ('load_state_dict', 'optimizer'), ('restore', 'rng')} <= fields:
            return True
    return False


def project_contract(package, spec):
    """Recognize the producer/reader protocol independently of experiment names."""
    with zipfile.ZipFile(package) as z:
        manifest = _metadata(z, 'project-manifest.json', 8 * 1024**2)
        if manifest['bundle_id'] != spec['project_bundle_id'] or manifest['harness']['resume']['supported']:
            return None
        if '{workspace}/run_output' not in manifest['harness']['command']:
            return None
        matrix = _metadata(z, 'assets/config/matrix.json')
        params = spec['params']
        arm = matrix['arms'][params['arm']]
        domain = params['domain']
        if arm['domain'] != domain or not matrix.get('execution_authorized'):
            return None
        profiles = arm['profiles'] if arm['seed'] == 42 else [params.get('chosen')]
        if arm.get('reuse'):
            profiles = [p for p in profiles if p != 'A']
        if not profiles or not all(isinstance(p, str) and re.fullmatch('[A-Za-z0-9_-]{1,64}', p) for p in profiles):
            return None
        # A weights export or a runner which insists on an empty output is not
        # a loader. Require the existing automatic full-state restore path.
        loaders = (z.read(item) for item in z.infolist() if item.file_size <= 256 * 1024
                   and item.filename.startswith(('source/', 'assets/parent/')) and item.filename.endswith('.py'))
        if not any(_reads_training_state(code) for code in loaders):
            return None
        seal = manifest['files'][f'assets/config/{domain}_seal.json']['sha256']
        return {'profiles': profiles, 'identity': {'domain': domain, 'arm': params['arm'],
                'backbone': arm['backbone'], 'seed': arm['seed'], 'seal': seal}}


def inspect_snapshot(archive, contract):
    if not all(re.fullmatch('[A-Za-z0-9_-]{1,64}', p) for p in contract['profiles']):
        raise ValueError('Invalid profile name')
    names = set(archive.namelist())
    if len(names) != len(archive.infolist()) or len(names) > 170:
        raise ValueError('Invalid profile archive')
    identity = _metadata(archive, 'execution_identity.json')
    if not all(identity.get(k) == v for k, v in contract['identity'].items()):
        raise ValueError('Checkpoint experiment or seal mismatch')
    if not re.fullmatch(r'(?i)(?:gpu-)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', identity['gpu']):
        raise ValueError('Invalid checkpoint GPU identity')
    allowed = {'execution_identity.json', 'selection.json'}
    epochs = {}
    for profile in contract['profiles']:
        latest, progress = profile + '/latest.pt', profile + '/progress.json'
        if latest not in names:
            break
        epoch = _metadata(archive, progress)['epoch']
        if type(epoch) is not int or epoch < 1 or not archive.getinfo(latest).file_size:
            raise ValueError('Invalid checkpoint epoch')
        epochs[profile] = epoch
        allowed.update((latest, progress))
        selected = {profile + '/selected.pt', profile + '/selection.json', profile + '_validation.json'}
        if not selected.issubset(names):
            break
        allowed.update(selected)
    if not epochs or names - allowed or any(i.compress_type != zipfile.ZIP_STORED for i in archive.infolist()):
        raise ValueError('Incomplete or unsupported profile set')
    return identity, epochs


def _load(path):
    # The legacy NumPy RNG includes a uint32 array. Support the two NumPy
    # module names without ever falling back to unrestricted pickle loading.
    import torch
    import numpy as np
    # NumPy 1.26 exposes _core without loading its multiarray submodule.
    if np.__version__.startswith('1.'):
        from numpy.core.multiarray import _reconstruct as reconstruct
    else:
        from numpy._core.multiarray import _reconstruct as reconstruct
    permitted = [reconstruct, np.ndarray, np.dtype, type(np.dtype('uint32'))]
    # Both spellings can occur in checkpoints carried between training images.
    for module in ('numpy.core.multiarray', 'numpy._core.multiarray'):
        if module != reconstruct.__module__:
            permitted.append((reconstruct, module + '._reconstruct'))
    with torch.serialization.safe_globals(permitted):
        return torch.load(path, map_location='cpu', weights_only=True)


def _sha(path):
    with path.open('rb') as source:
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
        return digest.hexdigest()


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding='utf-8')


def restore(archive_path, workspace, grant, device, params):
    """Stage only the expected profile files in a fresh attempt workspace."""
    import torch
    if (grant['adapter'] != CAPABILITY or _sha(archive_path) != grant['sha256']
            or device.lower().removeprefix('gpu-') != params['expected_gpu'].lower().removeprefix('gpu-')):
        raise ValueError('Wrong recovery archive or assigned device')
    dest = workspace / 'run_output'
    dest.mkdir()
    with zipfile.ZipFile(archive_path) as archive:
        identity, epochs = inspect_snapshot(archive, grant['contract'])
        if (epochs != grant['epochs'] or identity['gpu'] != grant['source_gpu']
                or any(identity[k] != params[k] for k in ('domain', 'arm'))):
            raise ValueError('Checkpoint identity changed')
        for name in archive.namelist():
            # inspect_snapshot admits only exact paths derived from safe identifiers.
            target = dest / name
            target.parent.mkdir(exist_ok=True)
            with archive.open(name) as source, target.open('xb') as out:
                shutil.copyfileobj(source, out, 1024 * 1024)
    _write(dest / 'execution_identity.json', dict(identity, gpu=device))
    selection = dest / 'selection.json'
    locks = json.loads(selection.read_bytes()) if selection.exists() else None
    for profile, epoch in epochs.items():
        folder = dest / profile
        latest = folder / 'latest.pt'
        state = _load(latest)
        who = state['identity']
        if (who['profile'] != profile or any(who.get(k) != v for k, v in identity.items())
                or state['epoch'] != epoch or len(state['history']) != epoch
                or state['history'][-1]['epoch'] != epoch or not state['model']
                or 'param_groups' not in state['optimizer']
                or not {'python', 'numpy', 'torch', 'cuda'} <= state['rng'].keys()
                or not {'bad', 'best', 'best_model'} <= state.keys()):
            raise ValueError('Incomplete training state for ' + profile)
        if device != identity['gpu']:
            state['identity'] = dict(who, gpu=device)
            torch.save(state, latest)
        # Native publication orders each progress marker after its model.
        (folder / 'progress.json').touch()
        del state
        chosen = folder / 'selected.pt'
        if not chosen.exists():
            continue
        lock_file = folder / 'selection.json'
        validation = dest / (profile + '_validation.json')
        lock = json.loads(lock_file.read_bytes())
        row = json.loads(validation.read_bytes())
        selected = _load(chosen)
        if (row['identity'] != who or selected['identity'] != who or selected['epoch'] != lock['epoch']
                or lock['checkpoint'] != _sha(chosen) or row['selection'] != lock
                or (locks and locks['locks'][profile] != lock)):
            raise ValueError('Invalid completed selection for ' + profile)
        if device != identity['gpu']:
            row['identity'] = selected['identity'] = dict(who, gpu=device)
            torch.save(selected, chosen)
            lock['checkpoint'] = _sha(chosen)
            row['selection'] = lock
            _write(validation, row)
            _write(lock_file, lock)
            if locks:
                locks['locks'][profile] = lock
    if locks:
        _write(selection, locks)
    return {'adapter': CAPABILITY, 'source_sha256': grant['sha256'], 'source_attempt': grant['source_attempt'],
            'source_gpu': identity['gpu'], 'target_gpu': device, 'epochs': epochs}


def prepare_attempt(run, workspace):
    import torch
    folder = Path(__file__).parent
    grant = json.loads((folder / 'grant.json').read_bytes())
    device = str(torch.cuda.get_device_properties(0).uuid)
    receipt = restore(folder / 'checkpoint.zip', workspace, grant, device, run.params)
    _write(run.output / f'platform-restore-{run.attempt}.json', receipt)
    print(json.dumps({'stage': 'platform_restore', **receipt}), flush=True)
