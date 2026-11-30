# Security policy

Do not open a public issue containing credentials, tokens, private keys,
database rows, personal data, raw access logs or unredacted request bodies.

Before committing, run `./scripts/validate-repository.sh` and inspect
`git diff --cached`. If a secret was committed, revoke or rotate it first;
removing it from the newest commit is not sufficient.

CI and deployment identities should have access only to the intended repository,
registry package and deployment directory. Production secrets belong in a
protected CI environment or a server-side file readable only by the service
account. They must not be passed as command-line arguments or written to logs.
