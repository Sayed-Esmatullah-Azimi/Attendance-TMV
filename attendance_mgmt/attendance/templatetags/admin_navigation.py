from django import template
from django.urls import reverse


register = template.Library()

SECTIONS = (
    ("Users and permissions", (
        ("auth", "User", "Users"),
        ("auth", "Group", "Groups"),
    )),
    ("System settings", (
        ("attendance", "APIUser", "API users"),
        ("attendance", "LocalIP", "Local IPs"),
        ("attendance", "Device", "Device configuration"),
        ("attendance", "GlobalFingerSlotConfiguration", "Finger-slot Configuration"),
        ("attendance", "AutoFetchSchedule", "Auto fetch schedules"),
    )),
    ("Monitoring", (
        ("attendance", "AutoFetchLog", "Scheduled runs"),
        ("attendance", "AutoFetchDeviceLog", "Device attempts"),
        ("attendance", "AutoFetchDeviceStatus", "Latest device status"),
    )),
)


@register.simple_tag(takes_context=True)
def admin_task_navigation(context):
    request = context["request"]
    models = {
        (app["app_label"], model["object_name"]): model
        for app in context.get("available_apps", ())
        for model in app["models"]
    }
    groups = []
    current_list = ""
    for title, entries in (*SECTIONS, ("Other settings", ())):
        links = []
        if title == "Other settings":
            entries = [(app, name, model["name"]) for (app, name), model in models.items()]
        for app, name, label in entries:
            model = models.pop((app, name), None)
            if model is None:
                continue
            url = model["admin_url"] or model["add_url"]
            if url:
                active = request.path.startswith(url)
                links.append({"label": label, "url": url, "active": active})
                if request.path == model["admin_url"]:
                    current_list = label
        if links:
            groups.append({"title": title, "links": links})

    if request.user.has_perm("attendance.import_cms"):
        groups.append({"title": "Data management", "links": [
            {"label": "Import from CMS", "url": reverse("cms_import")},
        ]})
    home = reverse("admin:index")
    return {"groups": groups, "home": home, "at_home": request.path == home, "current_list": current_list}
