"""Same-origin browser evidence for test clients (phaze-zfbb0).

``phaze.web.request_security`` refuses every state-changing request that lacks same-origin
evidence, unless it is header-less ``application/json``. The test clients talk to the app at
``http://test``, so this is the ``Origin`` the app's own pages would send. Shared here so a test
module that builds its own ``AsyncClient`` uses the same value as the ``client`` fixture.
"""

SAME_ORIGIN = "http://test"
SAME_ORIGIN_HEADERS: dict[str, str] = {"Origin": SAME_ORIGIN}
