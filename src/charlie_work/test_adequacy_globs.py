from __future__ import annotations

DEFAULT_TEST_PATH_GLOBS: tuple[str, ...] = (
    "tests/**",
    "**/tests/**",
    "test/**",
    "**/test/**",
    "src/*Test/**",
    "**/src/*Test/**",
    "test_*.py",
    "**/test_*.py",
    "*_test.py",
    "conftest.py",
    "**/conftest.py",
    "*Test.kt",
    "*Test.kts",
    "*.bats",
    "*.Tests.ps1",
    "*.test.[jt]s",
    "*.test.[jt]sx",
    "*.spec.[jt]s",
    "*.spec.[jt]sx",
)
