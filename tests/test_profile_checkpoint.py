from importlib.util import find_spec
import json
from pathlib import Path
import random
import unittest
from unittest.mock import patch
import zipfile

from expman import execution_transfer, profile_checkpoint as adapter
from tests.support import temporary_directory


class ProfileTests(unittest.TestCase):
    def test_no_restore_for_weights_only_or_comments(self):
        code = b"""latest = out / 'latest.pt'
if latest.exists():
    state = torch.load(latest)
    model.load_state_dict(state['model'])
    # opt.load_state_dict(state['optimizer'])
    # e.restore(state['rng'])
    best_model = state['best_model']
progress = out / 'progress.json'
"""
        self.assertFalse(adapter._reads_training_state(code))

    @unittest.skipUnless(find_spec("torch") and find_spec("numpy"), "requires PyTorch and NumPy")
    def test_cross_device_copy_preserves_training_trajectory(self):
        import numpy as np
        import torch
        random.seed(25)
        np.random.seed(26)
        torch.manual_seed(27)

        def train(model, opt, history, end):
            for epoch in range(len(history) + 1, end + 1):
                opt.zero_grad()
                x = torch.randn(6, 3) * random.random()
                loss = (model(x) - float(np.random.random())).square().mean()
                loss.backward()
                opt.step()
                history.append({"epoch": epoch, "loss": loss.item()})

        with temporary_directory() as tmp:
            root = Path(tmp)
            source, target = "aaaaaaaa-1111-2222-3333-123456789abc", "bbbbbbbb-1111-2222-3333-123456789abc"
            identity = dict(seed=42, domain="Beauty", arm="BX", backbone="model", seal="a" * 64)
            params = dict(domain="Beauty", arm="BX", expected_gpu="GPU-" + target)
            model = torch.nn.Linear(3, 1)
            opt = torch.optim.Adam(model.parameters(), lr=0.01)
            history = []
            train(model, opt, history, 3)
            state = dict(epoch=3, history=history, bad=0, best=None, best_model=None,
                         identity=dict(identity, gpu=source, profile="A"),
                         model=model.state_dict(), optimizer=opt.state_dict(),
                         rng=dict(python=random.getstate(), numpy=np.random.get_state(),
                                  torch=torch.get_rng_state(), cuda=None))
            torch.save(state, root / "latest.pt")
            archive = root / "checkpoint.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("execution_identity.json", json.dumps(dict(identity, gpu=source)))
                z.write(root / "latest.pt", "A/latest.pt")
                z.writestr("A/progress.json", '{"epoch":3}')
            grant = dict(adapter=adapter.CAPABILITY, source_gpu=source, source_attempt=1, epochs={"A": 3},
                         sha256=adapter._sha(archive), contract=dict(identity=identity, profiles=["A"]))
            train(model, opt, history, 6)
            workspace = root / "work-attempt-2"
            workspace.mkdir()
            with self.assertRaisesRegex(ValueError, "device"):
                adapter.restore(archive, workspace, grant, source, params)
            with zipfile.ZipFile(archive) as z, self.assertRaisesRegex(ValueError, "seal"):
                adapter.inspect_snapshot(z, dict(identity=dict(identity, seal="b"*64), profiles=["A"]))
            (root / "grant.json").write_text(json.dumps(grant), encoding="utf-8")
            from types import SimpleNamespace
            run = SimpleNamespace(params=params, output=root, attempt=2)
            with patch.object(adapter, "__file__", str(root / "profile_checkpoint.py")), \
                    patch.object(torch.cuda, "get_device_properties", return_value=SimpleNamespace(uuid=target)), \
                    patch("builtins.print"):
                adapter.prepare_attempt(run, workspace)
            receipt = json.loads((root / "platform-restore-2.json").read_bytes())
            self.assertEqual((receipt["source_gpu"], receipt["target_gpu"]), (source, target))
            latest = workspace / "run_output" / "A" / "latest.pt"
            self.assertIn(latest, execution_transfer._native_sources(root, 2))
            self.assertEqual(adapter._sha(archive), grant["sha256"])
            resumed = adapter._load(latest)
            self.assertEqual(resumed["identity"], dict(identity, gpu=target, profile="A"))
            other = torch.nn.Linear(3, 1)
            optimizer = torch.optim.Adam(other.parameters())
            other.load_state_dict(resumed["model"])
            optimizer.load_state_dict(resumed["optimizer"])
            random.setstate(resumed["rng"]["python"])
            np.random.set_state(resumed["rng"]["numpy"])
            torch.set_rng_state(resumed["rng"]["torch"])
            train(other, optimizer, resumed["history"], 6)
            self.assertEqual(history, resumed["history"])
            for x, y in zip(model.parameters(), other.parameters()):
                self.assertTrue(torch.equal(x, y))
