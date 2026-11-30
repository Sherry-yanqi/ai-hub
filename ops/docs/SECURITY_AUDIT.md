# Security audit for clean migration

Audit date: 2026-11-16 (Asia/Shanghai).

## Source repository

The source workspace was an initialized Git repository on `main` with zero
commits and no remote. Its only project content was the untracked
`ai-api-gateway` directory containing Compose/configuration templates,
documentation, an environment example and a real local `.env` file.

The local `.env` was mode 600 and excluded by the nested ignore rule. It was not
copied into this clean repository. The source repository had no Git objects or
historical commits to rewrite, so no credential existed in Git history.

## Clean repository controls

- New independent Git history; no source `.git` directory was copied.
- Root ignore rules exclude environment files, private keys, certificates,
  databases, Parquet files, backups, reports and logs.
- LiteLLM and Caddy contain examples only; no real host, domain or credential.
- Deployment image references must contain a full sha256 digest.
- Repository validation checks forbidden filenames, shell syntax, manifests,
  Compose rendering when available, and common credential patterns.
- CI uses read-only repository permission and does not receive deployment secrets.

## Scan results

No SSH private key, GitHub token, Alibaba Cloud access key, certificate private
key, server password, non-empty LiteLLM master key, API key, database, Parquet
file, backup or sensitive log was selected for the clean commit.

The only sensitive-class source file found by filename was
`ai-api-gateway/.env`; it remains solely in the preserved local source/backup and
is absent from this repository. Example files contain empty placeholders only.

Automated pattern matching is heuristic. Before every push, review the complete
staged diff and run `./scripts/validate-repository.sh` again.
