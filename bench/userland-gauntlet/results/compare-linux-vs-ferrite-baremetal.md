# Comparison: `baseline-linux` (baseline) vs `ferrite-baremetal`

| Metric | baseline-linux | ferrite-baremetal | Delta | Ratio |
| :--- | ---: | ---: | ---: | ---: |
| Helium cold start (ms) | 168.45 | 211.41 | +25.5% | 0.80x (slower) |
| Helium heavy DOM load (ms) | 126.61 | 107.81 | -14.8% | 1.17x (faster) |
| Helium JS compute (ms) | 26.65 | 26.30 | -1.3% | 1.01x (faster) |
| Helium interactive rAF (FPS) | 112.12 | 90.25 | -19.5% | 0.80x (slower) |
| Helium rAF p95 frame (ms) | 8.43 | 12.50 | +48.3% | 0.67x (slower) |
| Helium 5-page nav (ms) | 1500.59 | 1393.93 | -7.1% | 1.08x (faster) |
| OBS OpenGL init (ms) | 183.48 | 179.26 | -2.3% | 1.02x (faster) |
| OBS startup complete (ms) | 1575.66 | 1282.73 | -18.6% | 1.23x (faster) |
| OBS idle CPU (%) | 4.49 | 3.45 | -23.2% | 1.30x (faster) |
| OBS idle jitter p99 (ms) | 0.13 | 0.01 | -92.3% | 13.00x (faster) |
| FFmpeg 1080p60 x264 wall (s) | 0.96 | 0.90 | -5.4% | 1.06x (faster) |
| FFmpeg encode throughput (FPS) | 376.45 | 398.27 | +5.8% | 1.06x (faster) |
| FFmpeg sys CPU share (%) | 2.04 | 0.00 | -100.0% | 0.00x (faster) |
| FFmpeg load jitter p99 (ms) | 0.51 | 0.03 | -94.5% | 18.14x (faster) |
| C build zstd -j1 (s) | 15.85 | 15.41 | -2.8% | 1.03x (faster) |
| C build zstd -jN wall (s) | 7.58 | 9.69 | +27.9% | 0.78x (slower) |
| C build sys CPU share (%) | 2.81 | 0.00 | -100.0% | 0.00x (faster) |
| C build parallelism (x) | 11.88 | 0.00 | -100.0% | 0.00x (slower) |
| C build load jitter p99 (ms) | 1.18 | 80.81 | +6765.3% | 0.01x (slower) |
| Rust build ferrite clean (s) | 9.42 | 10.03 | +6.5% | 0.94x (slower) |
| Rust build sys CPU share (%) | 3.01 | 0.00 | -100.0% | 0.00x (faster) |
| Rust build parallelism (x) | 3.60 | 0.00 | -100.0% | 0.00x (slower) |
| Rust build load jitter p99 (ms) | 0.15 | 0.02 | -88.4% | 8.65x (faster) |
| Rust build incremental (s) | 7.72 | 8.30 | +7.5% | 0.93x (slower) |

