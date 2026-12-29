"""Checks that login tokens and personal details never reach the logs. AWS is faked in memory by moto."""
import json
from pathlib import Path
from unittest.mock import Mock

import boto3
import pytest
from moto import mock_aws

from manage_events import app

with mock_aws():
  # bgg_search reads its API token when imported
  boto3.client('ssm').put_parameter(Name='/test/bgg-token', Value='fake', Type='SecureString', Overwrite=True)
  from bgg_search import bgg_search

PLAYER = '00000000-0000-4000-8000-000000000001'
SITE = 'https://sandbox-events.dissonantconcord.com'
SECRETS = {
  'id token': 'secret-id-token',
  'access token': 'secret-access-token',
  'name': 'SecretName',
  'email': 'secret@example.com',
  'new email': 'new-secret@example.com',
  'phone': '+15555550123',
}


def request(resource, method, body=None, origin=SITE, groups='player', query=None):
  """A request shaped like API Gateway's, with a secret everywhere a real one has it."""
  headers = {'Content-Type': 'application/json', 'Authorization': SECRETS['id token']}
  if origin:
    headers['Origin'] = origin
  return {
    'resource': resource,
    'headers': headers,
    'multiValueHeaders': {name: [value] for name, value in headers.items()},
    'requestContext': {
      'httpMethod': method,
      'requestId': 'request-1',
      'authorizer': {'claims': {
        'sub': PLAYER, 'cognito:groups': groups, 'given_name': SECRETS['name'], 'email': SECRETS['email'],
      }},
    },
    'body': json.dumps(body) if body is not None else None,
    'queryStringParameters': query,
  }


@pytest.fixture
def logs(capsys):
  """Returns everything logged so far, after checking that it holds no secrets."""
  def read():
    output = capsys.readouterr()
    text = output.out + output.err
    assert [name for name, value in SECRETS.items() if value in text] == []
    return text
  return read


@pytest.fixture
def players():
  """Saves one player to the fake backend bucket."""
  with mock_aws():
    s3 = boto3.client('s3')
    for bucket in ('backend-test', 'frontend-test'):
      s3.create_bucket(Bucket=bucket)
    attributes = {'sub': PLAYER, 'given_name': SECRETS['name'], 'email': SECRETS['email'], 'phone_number': SECRETS['phone']}
    s3.put_object(Bucket='backend-test', Key='players_groups.json', Body=json.dumps({
      'Users': {PLAYER: {'groups': ['player'], 'attrib': attributes, 'Attributes': [
        {'Name': name, 'Value': value} for name, value in attributes.items()
      ]}},
      'Groups': {'player': [PLAYER]},
    }))
    yield


def profile(**changes):
  return {
    'user_id': PLAYER, 'given_name': SECRETS['name'], 'email': SECRETS['email'], 'phone_number': SECRETS['phone'],
    'accessToken': SECRETS['access token'], **changes,
  }


@pytest.mark.parametrize('handler', [app.lambda_handler, bgg_search.lambda_handler], ids=['manage_events', 'bgg_search'])
def test_origin_not_allowed(logs, handler):
  response = handler(request('/test', 'PUT', body=profile(), origin='https://other.example.com'), None)
  assert response['statusCode'] == 401
  first, second = logs().splitlines()
  # What is left must still be enough to troubleshoot with
  assert json.loads(first) == {
    'method': 'PUT', 'path': '/test', 'origin': 'https://other.example.com', 'request_id': 'request-1', 'auth_sub': PLAYER,
  }
  assert second.startswith('WARNING: origin')


def test_api_request_without_an_origin(logs):
  assert app.lambda_handler(request('/player/self', 'PUT', body=profile(), origin=None), None)['statusCode'] == 401
  assert '"request_id": "request-1"' in logs()


def test_direct_invoke_with_an_unknown_action(logs):
  event = {'action': 'unknown', 'accessToken': SECRETS['access token']}
  assert app.lambda_handler(event, None)['statusCode'] == 401
  assert '{"action": "unknown", "keys": ["accessToken", "action"]}' in logs()


@pytest.mark.parametrize('groups', ['player', ''])
def test_denied_request(logs, groups):
  assert app.lambda_handler(request('/player', 'PUT', body=profile(), groups=groups), None)['statusCode'] == 401
  assert PLAYER in logs()


def test_denied_request_without_groups(logs):
  assert app.authorize(request('/player', 'PUT'), [], ['admin']) is False
  assert 'Not authorized' in logs()


def test_failed_profile_update(players, logs):
  # Fails because the fake Cognito does not know the access token, which its error message quotes
  response = app.lambda_handler(request('/player/self', 'PUT', body=profile(email=SECRETS['new email'])), None)
  assert response['statusCode'] == 400
  text = logs()
  assert f'ERROR: update_user_attributes failed for {PLAYER}: NotAuthorizedException' in text
  assert '"changed_attributes": ["email"]' in text


def test_failed_profile_update_does_not_quote_a_malformed_token(players, logs):
  # boto3 quotes the value it rejects
  body = profile(email=SECRETS['new email'], accessToken=[SECRETS['access token']])
  assert app.lambda_handler(request('/player/self', 'PUT', body=body), None)['statusCode'] == 400
  assert 'ParamValidationError' in logs()


def test_profile_update_without_changes(players, logs):
  response = app.lambda_handler(request('/player/self', 'PUT', body=profile()), None)
  assert json.loads(response['body']) == {'message': 'No Changes'}
  assert PLAYER in logs()


def test_successful_profile_update(players, logs, monkeypatch):
  cognito = Mock()
  cognito.update_user_attributes.return_value = {'CodeDeliveryDetailsList': [{'Destination': SECRETS['new email']}]}
  cognito.admin_get_user.return_value = {'Username': PLAYER, 'UserAttributes': [
    {'Name': 'sub', 'Value': PLAYER}, {'Name': 'given_name', 'Value': SECRETS['name']},
    {'Name': 'email', 'Value': SECRETS['new email']},
  ]}
  real_client = boto3.client
  monkeypatch.setattr(app.boto3, 'client', lambda name, **kwargs: cognito if name == 'cognito-idp' else real_client(name, **kwargs))
  response = app.lambda_handler(request('/player/self', 'PUT', body=profile(email=SECRETS['new email'])), None)
  assert json.loads(response['body'])['message'] == 'Attributes Updated'
  assert '"attrib": "email"' in logs()


def test_player_with_missing_details(logs):
  user = {'attrib': {'email': SECRETS['email'], 'phone_number': SECRETS['phone']}}
  with pytest.raises(SystemExit):
    app.reduceUserAttrib({'Users': {PLAYER: user}, 'Groups': {}})
  assert PLAYER in logs()


def test_failed_thumbnail_request(logs, monkeypatch):
  # requests quotes a header it rejects, such as an API token saved with a line break
  monkeypatch.setattr(bgg_search, '_bgg_api_token', SECRETS['access token'] + '\n')
  monkeypatch.chdir(Path(bgg_search.__file__).parent)
  response = bgg_search.lambda_handler({'queryStringParameters': {'game': 'Brass: Birmingham'}}, None)
  assert response['statusCode'] == 200
  assert 'Failed to fetch thumbnails: InvalidHeader' in logs()
