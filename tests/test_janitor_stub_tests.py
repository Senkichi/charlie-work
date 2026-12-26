from __future__ import annotations

from pathlib import Path

from _janitor_fixtures import (
    _config,
    _green_checks,
    _green_pr,
    _test_adequacy_config,
)

from charlie_work.janitor import (
    check_stub_tests,
    run_janitor,
)


def test_check_stub_tests_pass_body_marker() -> None:
    diff = '''diff --git a/tests/test_feature.py b/tests/test_feature.py
new file mode 100644
index 0000000..1234567
--- /dev/null
+++ b/tests/test_feature.py
@@ -0,0 +1,6 @@
+def test_pass_stub():
+    pass  # placeholder
+def test_ellipsis_stub():
+    ...
+def test_docstring_stub():
+    """docstring"""
'''
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert len(warnings) == 3
    assert any("test_pass_stub" in w for w in warnings)
    assert any("test_ellipsis_stub" in w for w in warnings)
    assert any("test_docstring_stub" in w for w in warnings)


def test_check_stub_tests_assert_constant_ignores_product_references() -> None:
    diff = """diff --git a/src/feature.py b/src/feature.py
index 123..456 100644
--- a/src/feature.py
+++ b/src/feature.py
@@ -1,2 +1,2 @@
 def feature():
-    return 1
+    return 2
diff --git a/tests/test_feature.py b/tests/test_feature.py
new file mode 100644
index 0000000..1234567
--- /dev/null
+++ b/tests/test_feature.py
@@ -0,0 +1,9 @@
+from feature import do_thing
+from other import UNRELATED
+def test_do_thing_works():
+    assert do_thing() is not None
+def test_constant_stub():
+    assert UNRELATED > 0
+def test_local_only():
+    result = do_thing()
+    assert result == 1
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert any("test_constant_stub" in w and "assert-constant" in w for w in warnings)
    assert not any("test_do_thing_works" in w for w in warnings)
    assert not any("test_local_only" in w for w in warnings)


def test_check_stub_tests_seam_name_mismatch() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
new file mode 100644
index 0000000..1234567
--- /dev/null
+++ b/tests/test_feature.py
@@ -0,0 +1,5 @@
+def test_call_model_smoke():
+    assert True
+def test_call_model_real():
+    call_model()
+def test_route_smoke():
+    assert True
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert any("test_call_model_smoke" in w and "seam-name" in w for w in warnings)
    assert any("test_route_smoke" in w and "seam-name" in w for w in warnings)
    assert not any("test_call_model_real" in w and "seam-name" in w for w in warnings)


def test_check_stub_tests_async_body_is_flagged() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
new file mode 100644
index 0000000..1234567
--- /dev/null
+++ b/tests/test_feature.py
@@ -0,0 +1,2 @@
+async def test_async_pass_stub():
+    pass
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert any("test_async_pass_stub" in w for w in warnings)


def test_check_stub_tests_gutted_existing_body_is_flagged() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
index 123..456 100644
--- a/tests/test_feature.py
+++ b/tests/test_feature.py
@@ -1,3 +1,2 @@
 def test_existing():
-    result = feature()
-    assert result
+    pass
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert any("test_existing" in w for w in warnings)


def test_check_stub_tests_unmodified_test_not_flagged_by_added_blank_line() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
index 123..456 100644
--- a/tests/test_feature.py
+++ b/tests/test_feature.py
@@ -1,4 +1,5 @@
 def test_one():
     pass
+
 def test_two():
     pass
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert not any("test_one" in w or "test_two" in w for w in warnings)


def test_check_stub_tests_added_decorator_does_not_flag_unrelated_test() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
index 123..456 100644
--- a/tests/test_feature.py
+++ b/tests/test_feature.py
@@ -1,4 +1,5 @@
+@pytest.mark.slow
 def test_one():
     pass
 def test_two():
     pass
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert not any("test_one" in w or "test_two" in w for w in warnings)


def test_check_stub_tests_async_helper_reference_not_assert_constant() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
new file mode 100644
index 0000000..1234567
--- /dev/null
+++ b/tests/test_feature.py
@@ -0,0 +1,7 @@
+async def _drain_queue():
+    return 1
+
+
+def test_helper_is_exported():
+    handler = _drain_queue
+    assert handler is _drain_queue
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert not any("test_helper_is_exported" in w for w in warnings)


def test_check_stub_tests_gutted_existing_async_body_is_flagged() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
index 123..456 100644
--- a/tests/test_feature.py
+++ b/tests/test_feature.py
@@ -1,3 +1,2 @@
 async def test_existing_async():
-    result = await feature()
-    assert result
+    pass
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert any("test_existing_async" in w for w in warnings)


def test_check_stub_tests_deletion_only_gutted_body_is_flagged() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
index 123..456 100644
--- a/tests/test_feature.py
+++ b/tests/test_feature.py
@@ -1,4 +1,2 @@
 def test_existing():
     '''checks the feature'''
-    result = feature()
-    assert result
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert any("test_existing" in w for w in warnings)


def test_check_stub_tests_deletion_near_healthy_test_not_flagged() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
index 123..456 100644
--- a/tests/test_feature.py
+++ b/tests/test_feature.py
@@ -1,4 +1,3 @@
 def test_existing():
     result = feature()
     assert result
-# stale comment
"""
    warnings = check_stub_tests(diff, _test_adequacy_config())

    assert not any("test_existing" in w for w in warnings)


def test_run_janitor_appends_stub_warnings_from_pr_diff() -> None:
    diff = """diff --git a/tests/test_feature.py b/tests/test_feature.py
new file mode 100644
index 0000000..1234567
--- /dev/null
+++ b/tests/test_feature.py
@@ -0,0 +1,2 @@
+def test_pass_stub():
+    pass  # placeholder
"""
    verdict = run_janitor(
        _green_pr(), _green_checks(), _config(), repo_root=Path.cwd(), pr_diff=diff
    )

    assert verdict.ok is True
    assert any("test_pass_stub" in w for w in verdict.warnings)
