"""Read-only Python startup hook for a single A6000 training process."""
import os
import sys
import time


MIB = 1024 * 1024
ANCHOR_MB = 2


def reserve(torch, requested, margin):
    cuda = torch.cuda
    if cuda.device_count() != 1 or cuda.get_allocator_backend() != "native":
        raise RuntimeError("需要单卡和 PyTorch 原生 CUDA 分配器")
    size = (requested + ANCHOR_MB) * MIB
    # Another tenant can allocate between nvidia-smi and CUDA initialization.
    # Wait before executing any model code, without holding a partial slab.
    waiting = False
    while True:
        free, total = cuda.mem_get_info()
        if size + margin * MIB > total:
            raise RuntimeError("显存申请和安全余量超过设备容量")
        if free >= size + margin * MIB:
            try:
                slab = torch.empty(size, device="cuda", dtype=torch.uint8)
                break
            except cuda.OutOfMemoryError:
                pass
        if not waiting:
            print(f"ExLab 正在等待 {requested} MiB 显存，安全余量 {margin} MiB，当前空闲 {free // MIB} MiB",
                  file=sys.stderr, flush=True)
            waiting = True
        time.sleep(5)

    # Split one native large-pool segment. Keeping its first block live
    # prevents empty_cache() from returning the segment to other processes.
    # The remainder is immediately reusable by training on the same stream.
    address = slab.data_ptr()
    del slab
    anchor = torch.empty(ANCHOR_MB * MIB, device="cuda", dtype=torch.uint8)
    cuda.empty_cache()
    if (anchor.data_ptr() != address or cuda.memory_reserved() - cuda.memory_allocated() < requested * MIB):
        raise RuntimeError("当前 CUDA 分配器无法保留可复用的显存块，请检查分配器配置")
    cuda.reset_peak_memory_stats()
    print(f"ExLab 已为训练预留 {requested} MiB 显存，进程退出时释放", file=sys.stderr, flush=True)
    return anchor


def start():
    if not os.environ.get("EXLAB_VRAM_MB") or sys.argv[0] in (
            "/workspace/code/.expman/runtime/harness.py", "/exlab-restore/harness.py"):
        return
    # Spawned data loaders must not reserve the same budget again.
    requested = int(os.environ.pop("EXLAB_VRAM_MB"))
    margin = int(os.environ.pop("EXLAB_VRAM_MARGIN_MB"))
    import torch
    torch.cuda._exlab_vram_anchor = reserve(torch, requested, margin)


if __name__ == "sitecustomize":
    try:
        start()
    except Exception as error:
        # Python normally ignores exceptions from sitecustomize.
        raise SystemExit(f"ExLab 显存预留失败，训练未启动。{error}") from error
