from types import SimpleNamespace

from django.contrib import admin
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext

from .management_views import department_path
from .models import Branch, Department, Device


class QueryRegressionTests(TestCase):
    def test_department_path_uses_loaded_hierarchy_at_any_depth(self):
        parent = None
        departments = []
        for depth in range(12):
            parent = Department.objects.create(
                department_name=f"Level {depth}", parent_department=parent,
            )
            departments.append(parent)
        with CaptureQueriesContext(connection) as queries:
            path = department_path(parent, lookup={item.pk: item for item in departments})
        self.assertEqual(path, " / ".join(item.department_name for item in departments))
        self.assertEqual(len(queries), 0)
        with CaptureQueriesContext(connection) as queries:
            fallback_path = department_path(parent)
        self.assertEqual(fallback_path, path)
        self.assertEqual(len(queries), 1)

    def test_device_admin_reuses_branch_choices_across_editable_rows(self):
        for index in range(10):
            Branch.objects.create(branch_name=f"Branch {index}", type="school")
        request = RequestFactory().get("/admin/attendance/device/")
        request.resolver_match = SimpleNamespace(url_name="attendance_device_changelist")
        field = Device._meta.get_field("branch")
        device_admin = admin.site._registry[Device]
        with CaptureQueriesContext(connection) as queries:
            for _ in range(25):
                choices = list(device_admin.formfield_for_foreignkey(field, request).choices)
        self.assertEqual(len(queries), 1)
        self.assertEqual(len(choices), 11)  # Blank option plus ten branches.
        selected = device_admin.formfield_for_foreignkey(field, request).clean(str(choices[1][0]))
        self.assertEqual(selected.pk, choices[1][0])
