# Userland Benchmark Gauntlet — `baseline-linux`

- **OS / Kernel:** `Linux 7.3.7-arch1-1`
- **CPU:** `13th Gen Intel(R) Core(TM) i7-13700` (24 logical CPUs), **128521 MiB RAM**
- **Session:** `wayland` (`wayland-1`)
- **Tooling:** `gcc (GCC) 16.2.1 20260810` · `rustc 1.100.1 (20ddd0171 2026-11-25) (Arch Linux rust 1:1.100.1-1)` · `Helium 0.22.7.1 (Chromium 158.0.8127.107)` · `OBS Studio - 33.0.3`
- **Timestamp:** `2026-12-13T13:53:19-0800`

## Summary Metrics

| Stage | Metric | Value |
| :--- | :--- | ---: |
| **Helium** | Fresh-profile cold start -> CDP ready | **168 ms** |
| **Helium** | Heavy DOM (3,500 cards) load | **127 ms** |
| **Helium** | JS 250k Float64 compute | **26.6 ms** |
| **Helium** | Interactive 90-frame Canvas+DOM rAF | **112.1 FPS** (p95 8.4 ms, p99 31.6 ms) |
| **Helium** | 5-page rapid navigation chain | **1501 ms** |
| **Helium** | Process-tree RSS / Shutdown | 2112 MiB / 15 ms |
| **OBS Studio** | EGL/OpenGL init ready | **183 ms** |
| **OBS Studio** | Fresh-profile startup complete | **1576 ms** |
| **OBS Studio** | 3s live idle CPU / RSS | 4.5% / 351 MiB |
| **OBS Studio** | Idle 10ms wakeup jitter (p99) / Shutdown | 0.13 ms / 164 ms |
| **FFmpeg x264** | 1080p60 360-frame encode wall time | **0.956 s** (376.4 FPS) |
| **FFmpeg x264** | User / Sys CPU (parallelism) | 11.51s / 0.24s (2.0% sys, 12.3x) |
| **FFmpeg x264** | Concurrent 10ms wakeup jitter (p99 / max) | **0.51 ms / 0.93 ms** |
| **C Build (zstd)** | `libzstd` single-core (`-j1`) | **15.848 s** |
| **C Build (zstd)** | All-core (`-j24`) full clean build | **7.577 s** |
| **C Build (zstd)** | User / Sys CPU (parallelism) | 86.52s / 2.49s (2.8% sys, 11.9x) |
| **C Build (zstd)** | Concurrent 10ms wakeup jitter (p99 / max) | **1.18 ms / 3.62 ms** |
| **Rust Build (ferrite)** | Clean `cargo build --release` | **9.419 s** |
| **Rust Build (ferrite)** | Clean User / Sys CPU (parallelism) | 32.90s / 1.02s (3.0% sys, 3.6x) |
| **Rust Build (ferrite)** | Concurrent 10ms wakeup jitter (p99) | **0.15 ms** |
| **Rust Build (ferrite)** | Incremental rebuild (`main.rs` touch) | **7.718 s** |
