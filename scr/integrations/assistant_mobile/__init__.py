"""The mobile assistant API: the ``eye_college.api.assistant.ask`` contract over the RAG core (WS3).

* ``contract.py``  -- the wire contract and the one status mapping table (pure)
* ``settings.py``  -- ``AssistantMobileSettings`` (read once at startup)
* ``auth.py``      -- bearer-token identity through ``frappe.auth.get_logged_user``
* ``store.py``     -- ``rag_mobile_assistant_turns`` and the turn's job/citations
* ``service.py``   -- ask / one turn / list, over the existing acceptance use case
* ``channel.py``   -- the dispatcher's mobile history and stored-only delivery
* ``routes.py``    -- the three routes and the lifespan wiring

Mounted only with ``ASSISTANT_MOBILE_API_ENABLED=true``.  A composition-root
package: it joins the Frappe REST adapters, the library selection validators
and the job ledger, like ``frappe_rest/inbox_runtime.py``.
"""
