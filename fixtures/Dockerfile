FROM python:3.12.11-alpine3.22
EXPOSE 8080
ARG FIXTURE_PREFIX=""
ENV FIXTURE_PREFIX=${FIXTURE_PREFIX}
CMD ["python", "-c", "import os, http.server as h; open('/tmp/index.html', 'w').write(os.getenv('FIXTURE_PREFIX', '') + os.environ['TEST_MARKER']); os.chdir('/tmp'); h.HTTPServer(('',8080), h.SimpleHTTPRequestHandler).serve_forever()"]
