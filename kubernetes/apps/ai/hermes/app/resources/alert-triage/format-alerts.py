"""Alertmanager payload on stdin -> {"alert_text": ...} for the alert-triage prompt.

Alert text is untrusted. Hermes expands @url:/@file: references in any inbound message
before the model runs, whatever tools the route allows, so every "@" is replaced.
Formatting here also avoids the 2,000-character cut Hermes applies to list fields.
A non-zero exit makes Hermes drop the webhook.
"""

import json
import sys

MAX_VALUE = 400
MAX_TOTAL = 8000


def clean(value):
    text = " ".join(str(value).split()).replace("@", "(at)")
    return text if len(text) <= MAX_VALUE else text[:MAX_VALUE] + "..."


def pairs(values, skip=()):
    return ", ".join(f"{clean(k)}={clean(v)}" for k, v in sorted(values.items()) if k not in skip)


payload = json.load(sys.stdin)
common = payload.get("commonLabels") or {}
alerts = payload.get("alerts") or []

lines = [f"Shared labels: {pairs(common) or 'none'}", f"Alerts in this message: {len(alerts)}"]
if payload.get("truncatedAlerts"):
    lines.append(f"Alerts left out by Alertmanager: {clean(payload['truncatedAlerts'])}")
for number, alert in enumerate(alerts, 1):
    lines.append(f"{number}. {clean(alert.get('status', 'unknown'))} since {clean(alert.get('startsAt', 'unknown'))}")
    lines.append(f"   labels: {pairs(alert.get('labels') or {}, skip=common) or 'same as shared'}")
    for name in ("summary", "description", "message"):
        if (alert.get("annotations") or {}).get(name):
            lines.append(f"   {name}: {clean(alert['annotations'][name])}")

text = "\n".join(lines)
if len(text) > MAX_TOTAL:
    text = text[:MAX_TOTAL] + "\n(cut off: more alerts than shown)"
json.dump({"alert_text": text}, sys.stdout)
