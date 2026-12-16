# Busy Beaver voice-stage latency

The saved examples use synthetic text and a placeholder timestamp. Measurements and match counts come from the original run.

Timings are median / min over successful trials. Realtime total starts after session setup and includes sending the input. Recorded audio is uploaded without playback pacing. Buffered WAV total includes resampling to 16 kHz. JSON contains individual trials and errors.

| Stage | Mode | Model | Input | OK | Total (s) | First audio (s) | WS setup (s) | Quality |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| STT | file | gpt-4o-mini-transcribe | rec-1 | 3/3 | 1.233 / 0.641 | — | — | WER 0.0% / 0.0% |
| STT | file | gpt-transcribe | rec-1 | 3/3 | 0.905 / 0.781 | — | — | WER 5.9% / 5.9% |
| STT | transcription websocket | gpt-live-transcribe | rec-1 | 3/3 | 2.480 / 2.335 | — | 0.887 / 0.747 | WER 11.8% / 5.9% |
| STT | transcription websocket | gpt-realtime-whisper | rec-1 | 3/3 | 2.189 / 2.160 | — | 0.506 / 0.418 | WER 11.8% / 11.8% |
| STT | file | gpt-4o-mini-transcribe | rec-2 | 3/3 | 0.786 / 0.759 | — | — | WER 0.0% / 0.0% |
| STT | file | gpt-transcribe | rec-2 | 3/3 | 0.717 / 0.675 | — | — | WER 0.0% / 0.0% |
| STT | transcription websocket | gpt-live-transcribe | rec-2 | 3/3 | 2.836 / 2.737 | — | 0.490 / 0.416 | WER 0.0% / 0.0% |
| STT | transcription websocket | gpt-realtime-whisper | rec-2 | 3/3 | 2.800 / 2.437 | — | 0.444 / 0.359 | WER 0.0% / 0.0% |
| STT | file | gpt-4o-mini-transcribe | rec-3 | 3/3 | 1.222 / 0.874 | — | — | WER 0.0% / 0.0% |
| STT | file | gpt-transcribe | rec-3 | 3/3 | 0.912 / 0.693 | — | — | WER 0.0% / 0.0% |
| STT | transcription websocket | gpt-live-transcribe | rec-3 | 3/3 | 3.837 / 3.729 | — | 0.489 / 0.420 | WER 0.0% / 0.0% |
| STT | transcription websocket | gpt-realtime-whisper | rec-3 | 3/3 | 3.507 / 3.420 | — | 0.509 / 0.411 | WER 0.0% / 0.0% |
| Summary | chat completions | gpt-6-luna | burrito t1 g1 | 3/3 | 1.382 / 1.274 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | burrito t1 g1 | 3/3 | 1.013 / 0.991 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | burrito t1 g1 | 3/3 | 0.940 / 0.893 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | burrito t1 g1 | 3/3 | 0.771 / 0.743 | — | — | 3/3 matched all five fields |
| Summary | verbatim | none | burrito t1 g1 | 3/3 | 0.000 / 0.000 | — | — | Preserves the reply's wording and perspective, with no structured fields. |
| Summary | chat completions | gpt-6-luna | burrito t1 g2 | 3/3 | 1.559 / 1.551 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | burrito t1 g2 | 3/3 | 1.325 / 1.316 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | burrito t1 g2 | 3/3 | 1.042 / 0.967 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | burrito t1 g2 | 3/3 | 1.049 / 1.005 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-6-luna | burrito t2 g1 | 3/3 | 1.449 / 1.067 | — | — | 2/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | burrito t2 g1 | 3/3 | 0.971 / 0.960 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | burrito t2 g1 | 3/3 | 1.121 / 0.971 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | burrito t2 g1 | 3/3 | 0.795 / 0.757 | — | — | 0/3 matched all five fields |
| Summary | verbatim | none | burrito t2 g1 | 3/3 | 0.000 / 0.000 | — | — | Preserves the reply's wording and perspective, with no structured fields. |
| Summary | chat completions | gpt-6-luna | burrito t2 g2 | 3/3 | 1.193 / 1.125 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | burrito t2 g2 | 3/3 | 1.209 / 1.161 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | burrito t2 g2 | 3/3 | 0.936 / 0.853 | — | — | 1/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | burrito t2 g2 | 3/3 | 0.872 / 0.778 | — | — | 3/3 matched all five fields |
| Summary | verbatim | none | burrito t2 g2 | 3/3 | 0.000 / 0.000 | — | — | Preserves the reply's wording and perspective, with no structured fields. |
| Summary | chat completions | gpt-6-luna | changed-total t1 g1 | 3/3 | 1.083 / 1.074 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | changed-total t1 g1 | 3/3 | 1.080 / 0.912 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | changed-total t1 g1 | 3/3 | 0.893 / 0.855 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | changed-total t1 g1 | 3/3 | 0.748 / 0.740 | — | — | 3/3 matched all five fields |
| Summary | verbatim | none | changed-total t1 g1 | 3/3 | 0.000 / 0.000 | — | — | Preserves the reply's wording and perspective, with no structured fields. |
| Summary | chat completions | gpt-6-luna | changed-total t1 g2 | 3/3 | 1.482 / 1.329 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | changed-total t1 g2 | 2/3 | 1.360 / 1.262 | — | — | 2/2 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | changed-total t1 g2 | 3/3 | 1.078 / 0.966 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | changed-total t1 g2 | 3/3 | 1.364 / 1.147 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-6-luna | changed-total t1 g3 | 3/3 | 1.496 / 1.347 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | changed-total t1 g3 | 3/3 | 1.319 / 1.302 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | changed-total t1 g3 | 3/3 | 1.173 / 1.130 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | changed-total t1 g3 | 3/3 | 1.429 / 1.369 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-6-luna | over-cap t1 g1 | 3/3 | 1.038 / 0.983 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | over-cap t1 g1 | 3/3 | 0.908 / 0.857 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | over-cap t1 g1 | 3/3 | 0.958 / 0.854 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | over-cap t1 g1 | 3/3 | 0.925 / 0.924 | — | — | 3/3 matched all five fields |
| Summary | verbatim | none | over-cap t1 g1 | 3/3 | 0.000 / 0.000 | — | — | Preserves the reply's wording and perspective, with no structured fields. |
| Summary | chat completions | gpt-6-luna | over-cap t1 g2 | 3/3 | 1.729 / 1.479 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | over-cap t1 g2 | 3/3 | 1.390 / 1.370 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | over-cap t1 g2 | 3/3 | 1.061 / 1.054 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | over-cap t1 g2 | 3/3 | 1.548 / 1.178 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-6-luna | split-cart t1 g1 | 3/3 | 0.906 / 0.880 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | split-cart t1 g1 | 3/3 | 1.139 / 0.970 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | split-cart t1 g1 | 3/3 | 0.892 / 0.736 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | split-cart t1 g1 | 3/3 | 0.890 / 0.794 | — | — | 3/3 matched all five fields |
| Summary | verbatim | none | split-cart t1 g1 | 3/3 | 0.000 / 0.000 | — | — | Preserves the reply's wording and perspective, with no structured fields. |
| Summary | chat completions | gpt-6-luna | split-cart t1 g2 | 3/3 | 1.576 / 1.574 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | split-cart t1 g2 | 3/3 | 1.513 / 1.372 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | split-cart t1 g2 | 3/3 | 1.112 / 1.057 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | split-cart t1 g2 | 3/3 | 1.217 / 1.160 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-6-luna | split-cart t1 g3 | 3/3 | 1.428 / 1.310 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | split-cart t1 g3 | 3/3 | 1.335 / 1.254 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | split-cart t1 g3 | 3/3 | 1.139 / 1.077 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | split-cart t1 g3 | 3/3 | 1.217 / 1.118 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-6-luna | split-cart t2 g1 | 3/3 | 1.267 / 0.975 | — | — | 2/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | split-cart t2 g1 | 3/3 | 1.084 / 0.953 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | split-cart t2 g1 | 3/3 | 0.951 / 0.847 | — | — | 0/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | split-cart t2 g1 | 3/3 | 0.855 / 0.802 | — | — | 0/3 matched all five fields |
| Summary | verbatim | none | split-cart t2 g1 | 3/3 | 0.000 / 0.000 | — | — | Preserves the reply's wording and perspective, with no structured fields. |
| Summary | chat completions | gpt-6-luna | split-cart t2 g2 | 3/3 | 0.882 / 0.877 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | split-cart t2 g2 | 3/3 | 1.177 / 1.052 | — | — | 1/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | split-cart t2 g2 | 3/3 | 0.978 / 0.938 | — | — | 2/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | split-cart t2 g2 | 3/3 | 0.935 / 0.801 | — | — | 3/3 matched all five fields |
| Summary | verbatim | none | split-cart t2 g2 | 3/3 | 0.000 / 0.000 | — | — | Preserves the reply's wording and perspective, with no structured fields. |
| Summary | chat completions | gpt-6-luna | synthetic chat cart | 3/3 | 1.500 / 1.414 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-nano | synthetic chat cart | 3/3 | 1.422 / 1.296 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-5.4-mini | synthetic chat cart | 3/3 | 1.119 / 1.107 | — | — | 3/3 matched all five fields |
| Summary | chat completions | gpt-4.1-mini | synthetic chat cart | 3/3 | 1.214 / 1.207 | — | — | 0/3 matched all five fields |
| TTS | streaming-pcm | gpt-4o-mini-tts | cart | 3/3 | 1.734 / 1.700 | 0.540 / 0.537 | — | — |
| TTS | buffered-wav | gpt-4o-mini-tts | cart | 3/3 | 2.194 / 1.857 | — | — | — |
| TTS | streaming-pcm | gpt-4o-mini-tts | dry-run | 3/3 | 1.395 / 1.366 | 0.500 / 0.473 | — | — |
| TTS | buffered-wav | gpt-4o-mini-tts | dry-run | 3/3 | 1.353 / 1.232 | — | — | — |
| TTS | streaming-pcm | tts-1 | cart | 3/3 | 1.998 / 1.734 | 1.303 / 1.128 | — | — |
| TTS | buffered-wav | tts-1 | cart | 3/3 | 1.885 / 1.860 | — | — | — |
| TTS | streaming-pcm | tts-1 | dry-run | 3/3 | 1.481 / 1.040 | 1.262 / 0.861 | — | — |
| TTS | buffered-wav | tts-1 | dry-run | 3/3 | 2.130 / 1.797 | — | — | — |
| Realtime | text to audio | gpt-realtime-2.1-mini | cart | 3/3 | 1.693 / 1.691 | 0.727 / 0.664 | 0.616 / 0.551 | — |
| Realtime | audio to transcript | gpt-realtime-2.1-mini | rec-1 | 3/3 | 0.780 / 0.722 | — | 0.645 / 0.398 | WER 0.0% / 0.0% |
| Realtime | text to audio | gpt-realtime-mini | cart | 3/3 | 1.244 / 1.198 | 0.430 / 0.367 | 0.412 / 0.387 | — |
| Realtime | audio to transcript | gpt-realtime-mini | rec-1 | 3/3 | 0.848 / 0.674 | — | 0.606 / 0.347 | WER 0.0% / 0.0% |
