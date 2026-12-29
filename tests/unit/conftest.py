"""Settings shared by the unit tests."""
import os
import sys

import pytest

# The Lambdas read their settings when imported. The credentials are fakes, so nothing can reach a real account.
os.environ.pop('AWS_PROFILE', None)
os.environ.update({
  'AWS_ACCESS_KEY_ID': 'testing',
  'AWS_SECRET_ACCESS_KEY': 'testing',
  'AWS_SESSION_TOKEN': 'testing',
  'AWS_DEFAULT_REGION': 'us-east-1',
  'BGG_API_TOKEN_PARAM': '/test/bgg-token',
  'BGG_USERNAME_PARAM': '/test/bgg-username',
  'BGG_PASSWORD_PARAM': '/test/bgg-password',
  'RANKS_BUCKET': 'backend-test',
  'RANKS_KEY': 'bgg_ranks/boardgames_ranks.csv',
  'RANKS_MAX_AGE_DAYS': '9',
  'mode': 'test',
  'table_name': 'events-test',
  'table_name_prod': 'events-prod-unused',
  's3_bucket': 'frontend-test',
  'backend_bucket': 'backend-test',
  'rsvp_sqs_url': 'set-by-fixture',
  'sns_topic': 'unused',
  'bgg_picture_fn': 'unused',
  'user_pool_id': 'unused',
  'user_pool_id_prod': 'unused',
  'cognito_cloudwatch_role': 'unused',
})


@pytest.fixture(autouse=True)
def search_uses_the_bundled_rankings(monkeypatch):
  """Stops searches from calling S3. Tests of the S3 copy set RANKS_BUCKET again."""
  module = sys.modules.get('bgg_search.bgg_search')
  if module:
    monkeypatch.setattr(module, 'RANKS_BUCKET', None)
    monkeypatch.setattr(module, '_ranks', {'rows': module._ranks['rows'], 'etag': None, 'checked': module._ranks['checked']})
