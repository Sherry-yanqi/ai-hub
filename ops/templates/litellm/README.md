# LiteLLM gateway template

This is a sanitized template derived from the prepared local gateway project.
It contains no real key, provider credential or server state. Verify the exact
release digest and security advisories before deployment. Keep `.env` mode 600,
bind port 4000 to loopback, and validate unauthenticated requests are rejected.

The current template has no upstream models and cannot make billable calls.
PostgreSQL-backed virtual keys, spend tracking and budgets are future work.
