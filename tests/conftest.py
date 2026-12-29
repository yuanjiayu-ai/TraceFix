"""Keep the unit suite independent of the developer's production .env."""
import os

os.environ.update(
    DEV_IN_MEMORY_MODE="true",
    LLM_API_KEY="",
    DOCKER_HOST="unix:///tmp/tracefix-unit-tests-no-engine.sock",
)
