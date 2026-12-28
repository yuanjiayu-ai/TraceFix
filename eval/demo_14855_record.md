# TraceFix 真实 `/api/v1/agent/run` 端到端验收记录（`django__django-14855`）

- **Instance ID**：`django__django-14855`
- **固定基线提交（`base_commit`）**：`475cffd1d64c690cdad16ede4d5e81985738ceb4`
- **API `task_id`**：`0759842e-f02b-4cfb-8eb3-38191f048b3c`
- **Agent 返回状态**：`CIRCUIT_BROKEN`（iterations=2）
- **目标验收用例（`FAIL_TO_PASS`）**：`['admin_views.tests.ReadonlyTest.test_readonly_foreignkey_links_custom_admin_site']`
- **基线验证（未打补丁）**：`exit_code=1`（Django test FAILED (1 ran, 1 failed, 0 errors)）
- **独立工作区 `git apply`**：`True`
- **补丁后目标用例结果**：`passed=True`（Django test OK (1 ran)）
- **回归测试（`PASS_TO_PASS`，159 项）**：`executed=True`，`passed=True`（Django test OK (159 ran)）

## API 返回的可应用 Unified Diff

```diff
--- a/django/contrib/admin/helpers.py
+++ b/django/contrib/admin/helpers.py
@@ -209,7 +209,11 @@
             remote_field.model._meta.model_name,
         )
         try:
-            url = reverse(url_name, args=[quote(remote_obj.pk)])
+            url = reverse(
+            url_name,
+            args=[quote(remote_obj.pk)],
+            current_app=self.model_admin.admin_site.name,
+        )
             return format_html('<a href="{}">{}</a>', url, remote_obj)
         except NoReverseMatch:
             return str(remote_obj)
```

## 独立工作区目标测试输出

```text
Testing against Django installed in '/workspace/django'
Found 1 test(s).
System check identified no issues (1 silenced).

Creating test database for alias 'default'...
.
----------------------------------------------------------------------
Ran 1 test in 0.072s

OK
Destroying test database for alias 'default'...
```
