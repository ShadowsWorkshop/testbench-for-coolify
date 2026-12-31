FROM python:3.12.11-alpine3.22
EXPOSE 8080
ARG FIXTURE_PREFIX=""
ENV FIXTURE_PREFIX=${FIXTURE_PREFIX}
# As PID 1 the fixture must handle Docker's stop signal explicitly.
CMD ["python", "-c", "import os, signal, sys, http.server as h; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); open('/tmp/index.html', 'w').write(os.getenv('FIXTURE_PREFIX', '') + os.environ['TEST_MARKER']); os.chdir('/tmp'); h.HTTPServer(('',8080), h.SimpleHTTPRequestHandler).serve_forever()"]
