from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import AsyncRequestFactory, TestCase

from registration.middleware.cloudflare import CloudflareMiddleware
from registration.middleware.logging import LoggingMiddleware


class TestAsgiMiddleware(TestCase):
    """Production serves the app with uvicorn over a unix socket."""

    def test_request_without_peer_address(self):
        request = AsyncRequestFactory().get(
            "/registration/",
            headers={
                "host": "testserver",
                "cf-connecting-ip": "203.0.113.9",
                "x-forwarded-proto": "https",
            },
        )
        request.META.pop("REMOTE_ADDR", None)
        request.is_secure = lambda: True
        request.user = AnonymousUser()
        request.session = self.client.session

        app = CloudflareMiddleware(LoggingMiddleware(lambda r: HttpResponse("ok")))
        with self.assertLogs("registration", "INFO") as logs:
            response = app(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            getattr(logs.records[0], "request.client_ip"), "203.0.113.9"
        )
