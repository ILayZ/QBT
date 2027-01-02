# Kraken resume procedure

Use runner commit `a45ce1db457835a9ccadd6526fa1c7b642ac51b8` in a clean checkout and the original locked CPU environment. Restore the frozen Kraken inputs using the source reconstruction commands in the study branch and check both digests against the published input pins.

Pass `--one-trial` to the normal research training command. Each process runs one complete trial and writes a paused ledger, or a passed ledger for the last trial. Copy each finished fold directory to a fresh archive as soon as the process exits with zero status. Include the ledger and checkpoint/proposal subdirectories and exclude raw market inputs. Save that archive in persistent storage with its archive SHA-256 and ledger SHA-256. Use a fresh archive name for each fold and completed trial count.

Before resuming, restore the latest verified archive into a fresh output directory and pass `--one-trial --resume-ledger-sha256 <expected ledger digest>`. The runner checks the exact protocol, manifest, roster, software and execution settings and verifies archived policies and proposals before selecting the next seed. A restart can lose the current trial; restore the previous complete archive and repeat only the unfinished trial with its original settings. Keep all failed attempts in the research record.

After all trial rosters pass, record the three final ledger digests externally, in fold order, before running the existing evaluator.
