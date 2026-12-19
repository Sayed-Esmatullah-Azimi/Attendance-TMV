import sqlite3
from django.contrib import messages
from django.core import signing
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from .exchange_views import access, authorize
from .fingerprint_backup import binding
from .models import Device,FingerprintSync
from .organization import backup_database
from .transfer_devices import digest


def review(user,s):
    return digest(user.pk,s.device_id,s.preview,s.serial,s.device.ip,s.last_attempt,s.report)


@transaction.atomic
def queue(user,data):
    action = data.get("action")
    for device in Device.objects.select_related("fingerprint_sync"):
        if data.get("device","all") not in ("all",str(device.pk)):
            continue
        s = getattr(device,"fingerprint_sync",None) or FingerprintSync(device=device)
        if s.status=="Synchronizing":
            continue
        if action=="preview" and not s.enabled:
            s.administrator=user
            s.preview=s.approved_identity=""
            s.request="preview"
        elif action=="approve" and s.status=="Review" and s.preview and s.serial and not s.enabled:
            if signing.loads(data.get("token",""),salt="fingerprint-review",max_age=1800)!=review(user,s):
                raise signing.BadSignature
            s.backup=backup_database("before-fingerprint-import")
            s.enabled=True
            s.administrator=user
            s.approved_identity=binding(device,s.serial)
            s.request="import"
        elif action=="sync" and s.enabled and not s.request:
            s.request="sync"
        elif action=="retry" and s.status in ("Offline","Busy","Failed") and (s.request or s.enabled):
            s.request=s.request or "sync"
        else:
            continue
        s.next_run,s.progress,s.status,s.message=None,0,"Pending",""
        s.save()


@access
@require_http_methods(["GET","POST"])
def report(request):
    authorize(request)
    if request.method=="POST":
        try:
            queue(request.user,request.POST)
        except (signing.BadSignature,OSError,sqlite3.Error):
            messages.error(request,"Preview expired or SQLite backup failed. Import blocked.")
        return redirect("fingerprint_report")
    states=[]
    for device in Device.objects.select_related("fingerprint_sync").order_by("name"):
        state=getattr(device,"fingerprint_sync",None) or FingerprintSync(device=device)
        if state.status=="Review" and state.preview:
            state.token=signing.dumps(review(request.user,state),salt="fingerprint-review")
        states.append(state)
    return render(request,"management/fingerprint_report.html",{"states":states})
