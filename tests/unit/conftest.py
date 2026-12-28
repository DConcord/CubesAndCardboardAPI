"""Settings shared by the unit tests."""
import os

# The Lambdas read their settings when imported. The credentials are fakes, so nothing can reach a real account.
os.environ.pop('AWS_PROFILE', None)
os.environ.update({
  'AWS_ACCESS_KEY_ID': 'testing',
  'AWS_SECRET_ACCESS_KEY': 'testing',
  'AWS_SESSION_TOKEN': 'testing',
  'AWS_DEFAULT_REGION': 'us-east-1',
  'BGG_API_TOKEN_PARAM': '/test/bgg-token',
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
