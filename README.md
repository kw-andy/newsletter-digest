# thread-digest — the newsletter digest job

The daily/weekly job behind **https://thread.just-go.dev**. Reads newsletters over
Gmail IMAP (List-Unsubscribe), editorializes them with Claude, writes a Jekyll post
into the sibling site directory, and archives the originals. Runs entirely in Docker.

- `run.sh`           orchestration (build digest image, run, build+deploy the site)
- `run.sh --weekly`  weekly edition for sources listed in `config.yaml` (e.g. Zeteo)
- `digest.py`        pipeline
- `prompt.txt`       the editorial brief (the file to tune)
- `config.yaml`      model, weekly sources, extra senders

Config and `.env` (see `.env.example`) stay on the server. The Jekyll site lives in
its own repo/dir (`~/thread.just-go.dev`).
