# Userland Benchmark Gauntlet — `ferrite-baremetal`

- **OS / Kernel:** `Linux 7.3.6-ferrite`
- **CPU:** `13th Gen Intel(R) Core(TM) i7-13700` (24 logical CPUs), **133848 MiB RAM**
- **Session:** `wayland` (`wayland-0`)
- **Tooling:** `gcc (GCC) 16.2.1 20260810` · `rustc 1.101.0-nightly (6f5da406b 2026-10-10)` · `Helium 0.22.5.1 (Chromium 158.0.8127.88)` · `OBS Studio - 33.0.3`
- **Timestamp:** `2026-12-13T14:01:14-0800`

## Summary Metrics

| Stage | Metric | Value |
| :--- | :--- | ---: |
| **Helium** | Fresh-profile cold start -> CDP ready | **211 ms** |
| **Helium** | Heavy DOM (3,500 cards) load | **108 ms** |
| **Helium** | JS 250k Float64 compute | **26.3 ms** |
| **Helium** | Interactive 90-frame Canvas+DOM rAF | **90.2 FPS** (p95 12.5 ms, p99 24.3 ms) |
| **Helium** | 5-page rapid navigation chain | **1394 ms** |
| **Helium** | Process-tree RSS / Shutdown | 2460 MiB / 7 ms |
| **OBS Studio** | EGL/OpenGL init ready | **179 ms** |
| **OBS Studio** | Fresh-profile startup complete | **1283 ms** |
| **OBS Studio** | 3s live idle CPU / RSS | 3.5% / 307 MiB |
| **OBS Studio** | Idle 10ms wakeup jitter (p99) / Shutdown | 0.01 ms / 163 ms |
| **FFmpeg x264** | 1080p60 360-frame encode wall time | **0.904 s** (398.3 FPS) |
| **FFmpeg x264** | User / Sys CPU (parallelism) | 0.00s / 0.00s (0.0% sys, 0.0x) |
| **FFmpeg x264** | Concurrent 10ms wakeup jitter (p99 / max) | **0.03 ms / 0.04 ms** |
| **C Build (zstd)** | `libzstd` single-core (`-j1`) | **15.410 s** |
| **C Build (zstd)** | All-core (`-j24`) full clean build | **9.689 s** |
| **C Build (zstd)** | User / Sys CPU (parallelism) | 0.00s / 0.00s (0.0% sys, 0.0x) |
| **C Build (zstd)** | Concurrent 10ms wakeup jitter (p99 / max) | **80.81 ms / 131.45 ms** |
| **Rust Build (ferrite)** | Clean `cargo build --release` | **10.032 s** |
| **Rust Build (ferrite)** | Clean User / Sys CPU (parallelism) | 0.00s / 0.00s (0.0% sys, 0.0x) |
| **Rust Build (ferrite)** | Concurrent 10ms wakeup jitter (p99) | **0.02 ms** |
| **Rust Build (ferrite)** | Incremental rebuild (`main.rs` touch) | **8.299 s** |
