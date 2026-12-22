"""Small API clients for hosted providers (Sentry, Better Stack, Feishu).

Credentials are read from environment variables only and are never logged,
echoed in errors, or written to files. Base URLs can be overridden by env
(SENTRY_URL, BETTERSTACK_API_URL), which is also how tests point the clients
at a local mock server.
"""
