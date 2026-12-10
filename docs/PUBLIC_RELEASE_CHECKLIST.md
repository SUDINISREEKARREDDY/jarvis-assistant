# Public release checklist

*Written 2026-12-10 (Run 6). The repository is **private** (decision D4) and nothing here has been done. Every step is
the owner's decision and the owner's action; the engineer does not change git configuration, rewrite history, change
repository visibility or pick a licence.*

Work through the sections in order. Do the history rewrite (§7) **last**, after everything else is clean, on a fresh
clone.

## 1. Git author name and email

Every commit records an author name and email, and a public repository shows them to everyone.

- Check what the history contains (prints addresses only to your own terminal):
  ```bash
  git log --all --format='%an <%ae>%n%cn <%ce>' | sort | uniq -c
  ```
  As of Run 6, all commits use one **personal** address.
- For future commits, use GitHub's private address (GitHub → Settings → Emails → "Keep my email addresses private"
  shows it, in the form `<id>+<username>@users.noreply.github.com`):
  ```bash
  git config user.email "<id>+<username>@users.noreply.github.com"     # in this repository only
  ```
  Optionally turn on "Block command line pushes that expose my email".
- Existing commits keep the old address until the history is rewritten (§7).
- `Co-Authored-By:` trailers in commit messages are public too; they name an assistant, not a person.

## 2. Third-party licences

| Item | Licence | What it means for a public repository |
|---|---|---|
| openWakeWord pretrained models (`hey_jarvis_v0.1.onnx`, melspectrogram, embedding) | **CC BY-NC-SA 4.0** | Non-commercial and share-alike. They are **not** in the repository (keep it that way). A public repository may point to them; any commercial use needs another wake engine (decision D2: sherpa-onnx KWS or a custom model). |
| Parakeet TDT 0.6B v2 (NVIDIA, MLX conversion by mlx-community) | **CC-BY-4.0** | Attribution required wherever it is used or described; keep the attribution in `voice/models.md` and in the portfolio README. |
| Kokoro-82M, kokoro-onnx files | Apache-2.0 | Keep the notice if redistributed (they are not). |
| Silero VAD, Whisper and whisper.cpp ggml weights | MIT | Keep the notice if redistributed (they are not). |
| qwen3:4b, llama3.2:3b | their model licences (the Llama licence has its own terms) | Downloaded by each user through Ollama; never committed. |
| Python packages (`requirements.lock`, `voice/requirements-voice*.txt`) and npm packages (`frontend/package-lock.json`) | various (mostly MIT, BSD, Apache-2.0) | Only listed, not vendored. Optional: generate a list with a licence tool before release. |

Piper (GPL-3.0) is not used (decision D3).

## 3. Secret scan

Scan the **whole history**, not only the current files; a secret deleted later is still in old commits.

```bash
# every tracked file, current state
git grep -nIE 'ghp_|gho_|github_pat_|AKIA[0-9A-Z]{16}|sk-ant-|sk-[A-Za-z0-9]{20,}|xox[abp]-|BEGIN [A-Z ]*PRIVATE KEY|password\s*[:=]'
# every change ever committed (added lines only)
git log --all -p --no-color | grep -nE '^\+.*(ghp_|gho_|github_pat_|AKIA[0-9A-Z]{16}|sk-ant-|sk-[A-Za-z0-9]{20,}|xox[abp]-|BEGIN [A-Z ]*PRIVATE KEY)'
# personal paths and addresses
git log --all -p --no-color | grep -nE '^\+.*(/Users/[a-z0-9]+|@gmail\.com)' | head
```

The test suite contains **fake** secrets on purpose (for the secret scanner). Check each hit; real ones must be
revoked first, then removed from history (§7). A dedicated scanner (for example gitleaks or trufflehog) is more
thorough, but installing one is your choice.

## 4. What must never be committed

- `data/` (the SQLite database, its `-wal`/`-shm` files, `data/backups/`, restore folders) — conversation history.
- Any audio: recordings, clips, `.wav`/`.flac`/`.mp3`/`.m4a` (JARVIS never writes audio; keep it that way).
- Models: anything from `voice-models/`, `*.onnx`, `*.safetensors`, `*.bin`, `*.gguf` — size and licences (§2).
- The voice token file and any `.env`, `*.pem`, `*.key`, keychain exports.
- The agent config (`jarvis-config/agent.json`) — it contains your folder paths and lives outside the repository.
- The approved folder `~/JARVIS-Files` and the agent audit log.
- `voice-env/`, `.venv/`, `node_modules/`, `frontend/dist/`.
- Run logs and reports in `../deliverables/` (they name local paths and machine details).

Check before release:
```bash
git ls-files | grep -iE '\.(db|sqlite3?|wav|flac|mp3|m4a|onnx|safetensors|gguf|bin|pem|key)$|(^|/)\.env|^data/(?!\.gitkeep)' -P
git ls-files | xargs -I{} du -k {} 2>/dev/null | sort -rn | head    # anything unexpectedly large
```
Only `data/.gitkeep` should appear for `data/`.

## 5. Repository licence

There is **no `LICENSE` file**. Without one, the code is "all rights reserved" even in a public repository: people can
read it but may not reuse it. Picking a licence (for example MIT or Apache-2.0 for reuse, or none for a portfolio
that is only to be read) is **the owner's decision**. Whatever you choose, it covers your code only, not the models
in §2.

## 6. Time Machine exclusion

JARVIS's `data/` folder is in Time Machine by default, so deleted conversations survive there. Your commands
(JARVIS never runs them):

```bash
tmutil addexclusion "$HOME/Desktop/JARVIS-Development/jarvis-mvp/data"
tmutil isexcluded   "$HOME/Desktop/JARVIS-Development/jarvis-mvp/data"     # expect [Excluded]
```
Or **System Settings → General → Time Machine → Options… → "+"**. Consider also `~/JARVIS-Files` and the
`jarvis-config` folder. Excluding does not delete existing backups; Time Machine thins them over time.

## 7. Rewriting history safely (only if §1 or §3 found something)

Rewriting changes every commit id. Pull requests, clones and branches made before it no longer match.

1. **Revoke** any real secret first. Rewriting does not un-leak a secret that was ever pushed.
2. Merge or close open pull requests; note which branches you keep.
3. Make a **backup** that you do not touch: `git clone --mirror <remote> jarvis-backup.git`.
4. Work in a **fresh mirror clone**, never in your working copy:
   ```bash
   git clone --mirror <remote> jarvis-rewrite.git && cd jarvis-rewrite.git
   # email: a mailmap file with one line:  New Name <new@users.noreply.github.com> <old@address>
   git filter-repo --mailmap ../mailmap.txt
   # a file that must disappear everywhere:
   git filter-repo --invert-paths --path path/to/file
   ```
   `git filter-repo` is a separate tool (installing it is your choice); it is safer than `git filter-branch`.
5. Check the result: §1 and §3 again, then run the three test suites on a normal clone of the rewritten repository.
6. Push the rewritten history (`git push --mirror --force`), then re-clone every working copy and worktree. Old
   clones must not be pushed again, or the old history comes back.
7. GitHub may keep old commits reachable by id for a while; if a secret was involved, ask GitHub Support to purge
   cached views.

## 8. Final checks before switching to public

- [ ] §1 author emails reviewed (history rewritten if needed); future commits use the noreply address
- [ ] §2 licences: models not committed; Parakeet attribution present; non-commercial wake model noted
- [ ] §3 secret scan of the whole history: only known test fixtures
- [ ] §4 no data, audio, models, tokens or configs tracked
- [ ] §5 licence chosen (or deliberately none)
- [ ] §6 Time Machine exclusion decided
- [ ] README and `docs/PORTFOLIO_README.md` re-read for personal details (paths, names) and outdated claims
- [ ] Repository settings: Issues/Discussions as wanted; no secrets in Actions; branch protection on `main`
