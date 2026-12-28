"""Checks that a deployed API rejects every kind of request swagger.yaml does not allow.

  python tests/deployed/check_enforcement.py sandbox

It sends one valid request to each route, then variations that break one rule each. It uses API Gateway's
test call with your AWS login and no signed-in player, so the Lambda refuses the valid writes and changes nothing.
CloudFront and the login check are not covered: the browser tests in CubesAndCardboardReact cover those.
"""
import copy
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import yaml
from botocore.config import Config

STACKS = {'sandbox': 'SandboxGameKnightsEventsAPI', 'dev': 'DEVGameKnightsEventsAPI'}
UUID = '00000000-0000-4000-8000-000000000001'
VALID_QUERY = {
  'dateGte': '2026-01-01', 'dateLte': 'today', 'tableType': 'prod', 'refresh': 'no', 'user_pool': 'prod',
  'startTime': '1766880000', 'endTime': '', 'game': 'zzzzzzzzzzzz', 'threshold': '100', 'bgg_id': '1',
}
# rsvp is checked only after the player is, which needs a signed-in player. tests/unit/test_rsvp.py covers it
SKIP_VALUE_CHECK = {'game', 'rsvp'}
JSON = 'application/json'
ORIGIN = 'https://sandbox-events.dissonantconcord.com'


def valid(schema):
  if 'enum' in schema: return schema['enum'][0]
  if 'pattern' in schema: return next(v for v in ('2026-01-01T18:00', '+13035550100') if re.search(schema['pattern'], v))
  kind = schema.get('type')
  if kind == 'object': return {name: valid(s) for name, s in schema.get('properties', {}).items()}
  if kind == 'array': return [valid(schema['items'])]
  if kind == 'integer': return 1
  if kind == 'boolean': return False
  return {'uuid': UUID, 'email': 'test@example.com', 'uri': 'https://example.com/a.png'}.get(schema.get('format'), 'text')


def broken_bodies(schema, body, where='body'):
  """Yields (description, body), each breaking one rule at any depth."""
  yield f'{where}: wrong type', 5 if schema['type'] != 'integer' else 'text'
  if schema['type'] == 'object':
    yield f'{where}: unknown field', {**body, 'unexpected': 'x'}
    for name in schema.get('required', []):
      yield f'{where}: no {name}', {k: v for k, v in body.items() if k != name}
    for name, child in schema.get('properties', {}).items():
      for description, value in broken_bodies(child, body[name], f'{where}.{name}'):
        yield description, {**body, name: value}
  if schema['type'] == 'array':
    for description, value in broken_bodies(schema['items'], body[0], f'{where}[0]'):
      yield description, [value]
  if 'enum' in schema: yield f'{where}: value not in list', 'unexpected'
  if 'pattern' in schema: yield f'{where}: does not match pattern', 'unexpected'
  if 'minimum' in schema: yield f'{where}: below minimum', schema['minimum'] - 1
  if schema.get('format') in ('uuid', 'email', 'uri'): yield f'{where}: not a {schema["format"]}', 'not valid'


def cases(route, schemas):
  query = {p['name']: VALID_QUERY.get(p['name']) or ('' if p['name'] in VALID_QUERY else valid(p['schema'])) for p in route.get('parameters', [])}
  schema = route['requestBody']['content'][JSON]['schema'] if 'requestBody' in route else None
  if schema and '$ref' in schema: schema = schemas[schema['$ref'].split('/')[-1]]
  body = valid(schema) if schema else None
  text = json.dumps(body) if schema else ''
  yield 'valid', True, query, text, JSON
  for p in route.get('parameters', []):
    if p.get('required'):
      yield f'no {p["name"]}', False, {k: v for k, v in query.items() if k != p['name']}, text, JSON
    if p['name'] not in SKIP_VALUE_CHECK:
      yield f'{p["name"]}: value not allowed', False, {**query, p['name']: 'not valid'}, text, JSON
  if not schema:
    return
  yield 'valid, with charset', True, query, text, f'{JSON}; charset=utf-8'
  yield 'no body', False, query, '', JSON
  yield 'body is not JSON', False, query, '{', JSON
  for description, value in broken_bodies(schema, body):
    yield description, False, query, json.dumps(copy.deepcopy(value)), JSON


def content_type_failures(config, env, routes):
  """The Lambda enforces Content-Type. API Gateway's test call ignores that header, so this calls the Lambda itself."""
  function = boto3.client('lambda', config=config)
  failures = sent = 0
  for method, path in routes:
    for content_type in ('text/plain', 'Application/JSON', None):
      event = {
        'resource': path, 'body': '{}', 'queryStringParameters': None,
        'headers': {'Origin': ORIGIN, **({'Content-Type': content_type} if content_type else {})},
        'requestContext': {'httpMethod': method},
      }
      r = json.load(function.invoke(FunctionName=f'manage_events_{env}', Payload=json.dumps(event))['Payload'])
      sent += 1
      if r.get('statusCode') != 415:
        failures += 1
        print(f'NOT REJECTED  {method} {path}  sent as {content_type}  -> {r.get("statusCode")}')
  return sent, failures


def main(env):
  config = Config(region_name='us-east-1', retries={'max_attempts': 10, 'mode': 'adaptive'}, max_pool_connections=10)
  stack = boto3.client('cloudformation', config=config).describe_stack_resource(StackName=STACKS[env], LogicalResourceId='EventsApiGateway')
  api_id = stack['StackResourceDetail']['PhysicalResourceId']
  api = boto3.client('apigateway', config=config)
  resources = {r['path']: r['id'] for r in api.get_resources(restApiId=api_id, limit=500)['items']}
  swagger = yaml.safe_load((Path(__file__).parents[2] / 'swagger.yaml').read_text())
  work = [
    (method.upper(), path, *case)
    for path, methods in swagger['paths'].items()
    for method, route in methods.items() if method != 'options'
    for case in cases(route, swagger['components']['schemas'])
  ]

  def send(item):
    method, path, _, _, query, body, content_type = item
    headers = {'Origin': ORIGIN} if path != '/gamesearch' else {}
    if content_type: headers['Content-Type'] = content_type
    r = api.test_invoke_method(restApiId=api_id, resourceId=resources[path], httpMethod=method, headers=headers, body=body,
                               pathWithQueryString=f'{path}?' + '&'.join(f'{k}={v.replace(" ", "%20")}' for k, v in query.items()))
    return r['status'], (r.get('body') or '')[:90]

  with ThreadPoolExecutor(8) as pool:
    results = list(pool.map(send, work))
  failures = 0
  for (method, path, description, allowed, *_), (status, text) in zip(work, results):
    rejected = status in (400, 415)
    if rejected == allowed:
      failures += 1
      print(f"{'WRONGLY REJECTED' if allowed else 'NOT REJECTED'}  {method} {path}  {description}  -> {status} {text}")
  sent, more = content_type_failures(config, env, sorted({(m, p) for m, p, *_ in work if m in ('POST', 'PUT')}))
  failures += more
  print(f'{len(work) + sent} requests, {failures} not handled as swagger.yaml describes')
  return 1 if failures else 0


if __name__ == '__main__':
  if len(sys.argv) != 2 or sys.argv[1] not in STACKS:
    sys.exit(f'Usage: check_enforcement.py {"|".join(STACKS)}')
  sys.exit(main(sys.argv[1]))
