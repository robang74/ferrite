# Ferrite OS vs Linux — Userland Benchmark Gauntlet

Self-contained, zero-third-party-dependency benchmark gauntlet designed to run identically on bare-metal Arch Linux and bare-metal Ferrite OS.

## Stages
1. **Helium Browser (`helium`)**: Fresh `--user-data-dir` cold startup to CDP readiness, deterministic 3,500-card CSS Grid/Flex DOM layout, 250k Float64 JS compute + 90-frame interactive Canvas 2D / DOM `requestAnimationFrame` pacing (FPS, p95/p99 frame time), 5-page rapid navigation chain, live web navigation, RSS, and clean shutdown.
2. **OBS Studio (`obs`)**: Fresh `XDG_CONFIG_HOME` startup milestone breakdown (Qt/Wayland -> EGL/OpenGL -> video init -> `Startup complete`), 3-second steady-state live idle CPU/RSS/context-switch + 10 ms wakeup jitter, and clean `SIGINT` teardown.
3. **FFmpeg 1080p60 x264 (`ffmpeg`)**: All-core 360-frame 1080p60 synthetic `libx264 -preset medium` + `aac` encode with concurrent 10 ms interactive scheduler wakeup jitter probe.
4. **All-Core C Build (`c_build`)**: `zstd 1.5.7` (147 `.c` files) built with `gcc` + `make` both single-core (`-j1` on `libzstd`) and all-core (`-j$(nproc)` full clean build) with `wait4` rusage (user/sys split, page faults, context switches) and concurrent 10 ms scheduler jitter probe.
5. **Rust Kernel Build (`rust_build`)**: Full clean `cargo build --release --offline` of `ferrite` itself (pinned `nightly-2026-10-11` toolchain) plus 3x incremental rebuilds touching `kernel/src/main.rs`, with rusage and concurrent scheduler jitter.

## Usage

```bash
# Run on Arch Linux (writes results/baseline-linux.{json,md})
./bench/userland-gauntlet/run.sh baseline-linux

# Run on bare-metal Ferrite OS (writes results/ferrite-baremetal.{json,md}
# and automatically prints + saves results/compare-linux-vs-ferrite-baremetal.md)
./bench/userland-gauntlet/run.sh ferrite-baremetal

# Run a single stage if iterating on a hotspot
python3 ./bench/userland-gauntlet/gauntlet.py --label ferrite-test --stages c_build,rust_build
```
