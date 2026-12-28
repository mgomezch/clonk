#!/usr/bin/env bash
# Generic S3 + CloudFront static deployment script for clonk.
#
# Builds production output (fail-closed privacy linter + draft exclusion),
# uploads dist/ with agent-friendly Content-Type headers, and invalidates
# CloudFront cache if CF_DIST_ID is set.
#
# Usage:
#   S3_BUCKET=my-bucket CF_DIST_ID=E1234567890 ./scripts/deploy-s3.sh
#   # or source a gitignored .env.deploy.local file automatically.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -f ".env.deploy.local" ]]; then
  # shellcheck disable=SC1091
  source ".env.deploy.local"
fi

: "${S3_BUCKET:?Set S3_BUCKET in environment or .env.deploy.local}"

python3 -m clonk build

# Sync with explicit UTF-8 MIME types so agents receive text/markdown for .md
# and text/plain for companion scripts rather than application/octet-stream.
aws s3 sync dist/ "s3://${S3_BUCKET}/" --delete \
  --exclude "*" \
  --include "*.html" \
  --content-type "text/html; charset=utf-8" \
  --cache-control "public, max-age=300"

aws s3 sync dist/ "s3://${S3_BUCKET}/" --delete \
  --exclude "*" \
  --include "*.css" \
  --content-type "text/css; charset=utf-8" \
  --cache-control "public, max-age=3600"

aws s3 sync dist/ "s3://${S3_BUCKET}/" --delete \
  --exclude "*" \
  --include "*.md" \
  --content-type "text/markdown; charset=utf-8" \
  --cache-control "public, max-age=300"

aws s3 sync dist/ "s3://${S3_BUCKET}/" --delete \
  --exclude "*" \
  --include "*.txt" \
  --include "*.py" \
  --include "*.sh" \
  --content-type "text/plain; charset=utf-8" \
  --cache-control "public, max-age=300"

aws s3 sync dist/ "s3://${S3_BUCKET}/" --delete \
  --exclude "*" \
  --include "*.json" \
  --content-type "application/json; charset=utf-8" \
  --cache-control "public, max-age=300"

aws s3 sync dist/ "s3://${S3_BUCKET}/" --delete \
  --exclude "*" \
  --include "feed.xml" \
  --content-type "application/atom+xml; charset=utf-8" \
  --cache-control "public, max-age=300"

aws s3 sync dist/ "s3://${S3_BUCKET}/" --delete \
  --exclude "*" \
  --include "rss.xml" \
  --content-type "application/rss+xml; charset=utf-8" \
  --cache-control "public, max-age=300"

aws s3 sync dist/ "s3://${S3_BUCKET}/" --delete \
  --exclude "*" \
  --include "sitemap.xml" \
  --content-type "application/xml; charset=utf-8" \
  --cache-control "public, max-age=300"

if [[ -n "${CF_DIST_ID:-}" ]]; then
  aws cloudfront create-invalidation --distribution-id "$CF_DIST_ID" --paths "/*" >/dev/null
  echo "Deployed dist/ to s3://${S3_BUCKET}/ and invalidated CloudFront ${CF_DIST_ID}."
else
  echo "Deployed dist/ to s3://${S3_BUCKET}/ (CF_DIST_ID unset; skipped invalidation)."
fi
