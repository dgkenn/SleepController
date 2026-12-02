Command channel for the SleepController box (see dashboard/api/app/control_channel.py).
requests.json: [{id, cmd, payload, issued}]; whitelisted commands only; replies appear in the
health snapshot's `control` block.
