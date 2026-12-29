"""Checks that everything swagger.yaml describes is enforced, by API Gateway or by the Lambda."""
import json
import re
from pathlib import Path

import boto3
import pytest
import yaml
from moto import mock_aws
from openapi_spec_validator import OpenAPIV30SpecValidator

from manage_events import app

with mock_aws():
  # bgg_search reads its API token when imported
  boto3.client('ssm').put_parameter(Name='/test/bgg-token', Value='fake', Type='SecureString')
  from bgg_search import bgg_search

SWAGGER = yaml.safe_load((Path(__file__).parents[2] / 'swagger.yaml').read_text())
VALIDATORS = SWAGGER['x-amazon-apigateway-request-validators']
DEFAULT_VALIDATOR = SWAGGER.get('x-amazon-apigateway-request-validator')
ORIGIN = 'https://sandbox-events.dissonantconcord.com'
PLAYER = '00000000-0000-4000-8000-000000000001'

ROUTES = [
  pytest.param(method.upper(), path, route, id=f'{method.upper()} {path}')
  for path, methods in SWAGGER['paths'].items()
  for method, route in methods.items() if method != 'options'
]
QUERY = [
  pytest.param(method, path, parameter, id=f"{method} {path} {parameter['name']}")
  for method, path, route in (p.values for p in ROUTES)
  for parameter in route.get('parameters', [])
]

# Values to try against each rule: what React sends, and things it should never send
SAMPLES = [
  '', 'all', 'ALL', '14d', 'today', '2026-12-27', '2026-12-27T18:00', '2026-1-1', 'prod', 'dev', 'yes', 'no', 'true',
  '0', '1', '99', '100', '101', '-1', '1.5', '1766880000', '17668800000', '١', 'attending', 'maybe', PLAYER, PLAYER + '\n', PLAYER[:-1], 'x; y',
]


def resolve(schema):
  if '$ref' in schema:
    return SWAGGER['components']['schemas'][schema['$ref'].removeprefix('#/components/schemas/')]
  return schema


def open_objects(schema, where='body'):
  schema = resolve(schema)
  if schema.get('type') == 'object' or 'properties' in schema:
    if schema.get('additionalProperties') is not False or not schema.get('properties'):
      yield where
    for name, child in schema.get('properties', {}).items():
      yield from open_objects(child, f'{where}.{name}')
  if 'items' in schema:
    yield from open_objects(schema['items'], f'{where}[]')


def unenforced_formats(schema, where='body'):
  schema = resolve(schema)
  if schema.get('format') not in (None, 'uuid', 'email', 'uri'):
    yield f"{where}: {schema['format']}"
  for name, child in schema.get('properties', {}).items():
    yield from unenforced_formats(child, f'{where}.{name}')
  if 'items' in schema:
    yield from unenforced_formats(schema['items'], f'{where}[]')


def allowed_by_swagger(schema, value):
  if 'enum' in schema:
    return value in schema['enum']
  if 'pattern' in schema:
    return bool(re.search(schema['pattern'], value, re.ASCII)) and not value.endswith('\n')
  if schema.get('format') == 'uuid':
    return bool(re.fullmatch('[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', value))
  if schema['type'] == 'integer':
    return bool(re.fullmatch('[0-9]+', value))
  return True


def lambda_rule(method, path, name):
  if (path, name) == ('/event/rsvp', 'rsvp'):
    return '|'.join(app.RSVP_VALUES)
  if (path, name) == ('/gamesearch', 'threshold'):
    return bgg_search.THRESHOLD_RULE
  return app.QUERY_RULES.get((method, path), {}).get(name)


def test_swagger_is_valid_openapi():
  # API Gateway silently skips parts it cannot read
  problems = [f"{list(e.absolute_path)}: {e.message}" for e in OpenAPIV30SpecValidator(SWAGGER).iter_errors()]
  assert problems == []


@pytest.mark.parametrize('method, path, route', ROUTES)
def test_validator_covers_what_the_route_describes(method, path, route):
  validator = VALIDATORS[route.get('x-amazon-apigateway-request-validator', DEFAULT_VALIDATOR)]
  if 'requestBody' in route:
    assert validator['validateRequestBody']
  if route.get('parameters'):
    assert validator['validateRequestParameters']


@pytest.mark.parametrize('method, path, route', ROUTES)
def test_body_is_described_where_api_gateway_reads_it(method, path, route):
  assert all(p['in'] in ('query', 'path', 'header') for p in route.get('parameters', []))
  if method in ('POST', 'PUT'):
    assert route['requestBody']['required'] is True
    assert list(route['requestBody']['content']) == ['application/json']
    schema = route['requestBody']['content']['application/json']['schema']
    assert '$ref' in schema or schema['type'] == 'object', 'API Gateway ignores a list unless it is a named schema'
    assert list(open_objects(schema)) == [], 'these accept unknown fields'
    assert list(unenforced_formats(schema)) == [], 'API Gateway does not check these formats, so use a pattern'


@pytest.mark.parametrize('method, path, parameter', QUERY)
def test_lambda_checks_the_same_query_values_as_swagger(method, path, parameter):
  rule = lambda_rule(method, path, parameter['name'])
  if (path, parameter['name']) == ('/gamesearch', 'game'):
    assert parameter['schema']['maxLength'] == bgg_search.MAX_GAME_LENGTH
    return # any text up to that length
  assert rule, 'API Gateway does not check query values, so the Lambda must'
  for value in SAMPLES:
    assert bool(re.fullmatch(rule, value, re.ASCII)) == allowed_by_swagger(parameter['schema'], value), value


def test_lambda_has_no_rules_for_unknown_parameters():
  described = {(p.values[0], p.values[1], p.values[2]['name']) for p in QUERY}
  assert {(*route, name) for route, rules in app.QUERY_RULES.items() for name in rules} <= described


@pytest.mark.parametrize('method, path, name', [(*route, name) for route, rules in app.QUERY_RULES.items() for name in rules])
def test_invalid_query_value_is_rejected(method, path, name):
  with mock_aws():
    response = app.lambda_handler({
      'resource': path,
      'headers': {'Origin': ORIGIN},
      'requestContext': {
        'httpMethod': method,
        'authorizer': {'claims': {'sub': PLAYER, 'cognito:groups': 'admin'}},
      },
      'body': None,
      'queryStringParameters': {name: 'not valid'},
    }, None)
  assert response['statusCode'] == 400
  assert json.loads(response['body']) == {'message': f'Invalid value for {name}'}


@pytest.mark.parametrize('threshold', ['0', '101', 'high', ''])
def test_invalid_threshold_is_rejected(threshold):
  response = bgg_search.lambda_handler({'queryStringParameters': {'game': 'Catan', 'threshold': threshold}}, None)
  assert response['statusCode'] == 400


@pytest.mark.parametrize('content_type', [None, '', 'text/plain', 'Application/JSON', 'application/jsonx', 'application/x-www-form-urlencoded'])
@pytest.mark.parametrize('method, path', [p.values[:2] for p in ROUTES if p.values[0] in ('POST', 'PUT')])
def test_body_that_is_not_sent_as_json_is_rejected(method, path, content_type):
  response = app.lambda_handler({
    'resource': path,
    'headers': {'Origin': ORIGIN, **({} if content_type is None else {'content-type': content_type})},
    'requestContext': {
      'httpMethod': method,
      'authorizer': {'claims': {'sub': PLAYER, 'cognito:groups': 'admin'}},
    },
    'body': '{}',
    'queryStringParameters': None,
  }, None)
  assert response['statusCode'] == 415


@pytest.mark.parametrize('values, accepted', [
  (['application/json'], True),
  (['application/json; charset=utf-8'], True),
  (['text/plain', 'application/json'], False),
])
def test_every_content_type_header_counts(values, accepted):
  event = {'headers': {'Content-Type': values[-1]}, 'multiValueHeaders': {'Content-Type': values}}
  assert app.is_json_request(event) is accepted


@pytest.mark.parametrize('date, accepted', [
  ('2026-06-20', True),
  ('2026-06-20T18:00', True),
  ('2026-06-20T18:00:00-06:00', True),
  ('2026-06-20T18:00:00.000Z', True),
  ('placeholder', False),
  ('', False),
  ('2026-13-20', False),
  ('2026-06-20 18:00', False),
])
@pytest.mark.parametrize('method', ['post', 'put'])
def test_event_date(method, date, accepted):
  schema = SWAGGER['paths']['/event'][method]['requestBody']['content']['application/json']['schema']
  assert bool(re.search(schema['properties']['date']['pattern'], date)) is accepted
