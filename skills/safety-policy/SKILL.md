---
name: safety-policy
description: Handle unavailable workers, budget limits and missing execution evidence.
---

Report the state recorded by the controller and the run ID. After a website request is approved, the scheduler can continue the waiting task. For waiting_policy, waiting_budget, waiting_worker or waiting_master, identify the missing condition and tell the user to resume the original run once it is resolved. The Telegram planner retries a timeout twice before leaving the request in waiting_master. Cite the execution record for each conclusion. If delivery evidence is missing, report the verification status and preserve the original run ID for follow-up.
