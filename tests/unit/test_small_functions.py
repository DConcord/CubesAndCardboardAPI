"""Tests bgg_search, bgg_picture and ops_digest. AWS is faked in memory by moto, and nothing is downloaded."""
import io
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from moto import mock_aws
from PIL import Image

os.environ.update({'MODE': 'test', 'ALERT_EMAIL_PARAM': '/test/alert-email', 'CLOUDFRONT_DISTRIBUTION_ID': 'unused'})
with mock_aws():
  # These read their settings when imported
  for name in ('/test/bgg-token', '/test/alert-email'):
    boto3.client('ssm').put_parameter(Name=name, Value='fake', Type='SecureString', Overwrite=True)
  from bgg_picture import app as picture_app
  from bgg_search import bgg_search
  from ops_digest import app as digest_app


class TestSearch:
  @pytest.fixture(autouse=True)
  def no_thumbnails(self, monkeypatch):
    monkeypatch.setattr(bgg_search, 'fetch_thumbnails', lambda ids: {})

  def search(self, game, threshold='80'):
    response = bgg_search.lambda_handler({'queryStringParameters': {'game': game, 'threshold': threshold}}, None)
    return response['statusCode'], json.loads(response['body'])

  def test_finds_a_game(self):
    status, results = self.search('Brass: Birmingham')
    assert status == 200
    assert results[0]['name'] == 'Brass: Birmingham'
    assert results[0]['partial_ratio'] == 100
    assert results[0]['thumbnail'] == ''

  def test_reads_the_rankings_once_and_does_not_change_them(self, monkeypatch):
    monkeypatch.setitem(bgg_search._ranks, 'rows', None)
    reads = Mock(side_effect=bgg_search.read_rows)
    monkeypatch.setattr(bgg_search, 'read_rows', reads)
    first = self.search('Brass: Birmingham')
    assert self.search('Brass: Birmingham') == first
    assert reads.call_count == 1
    assert not any('partial_ratio' in row or 'thumbnail' in row for row in bgg_search.load_ranks())

  def test_length_limit(self):
    assert self.search('x' * bgg_search.MAX_GAME_LENGTH)[0] == 200
    assert self.search('x' * (bgg_search.MAX_GAME_LENGTH + 1)) == (400, {'message': 'Invalid value for game'})


class TestImageRefresh:
  BGG_ID = '999999999'

  @pytest.fixture(autouse=True)
  def clean_tmp(self):
    def clean():
      for name in (f'/tmp/{self.BGG_ID}.png', f'/tmp/{self.BGG_ID}_original.png'):
        if os.path.exists(name):
          os.remove(name)
    clean()
    yield
    clean()

  def refresh(self, monkeypatch, color):
    """Runs the Lambda as if the image at pic_url were now this color."""
    image = io.BytesIO()
    Image.new('RGB', (100, 100), color).save(image, 'PNG')
    image.seek(0)
    monkeypatch.setattr(picture_app.requests, 'get', lambda *args, **kwargs: SimpleNamespace(raw=image))
    attributes = {'bgg_id': self.BGG_ID, 's3_bucket': 'images', 'pic_url': 'https://example.com/a.png', 'refresh_image': 'true'}
    picture_app.lambda_handler(
      {'Records': [{'Sns': {'MessageAttributes': {k: {'Type': 'String', 'Value': v} for k, v in attributes.items()}}}]}, None)

  def test_refreshing_twice_shows_the_new_image_both_times(self, monkeypatch):
    with mock_aws():
      s3 = boto3.client('s3')
      s3.create_bucket(Bucket='images')
      cloudfront = Mock()
      real_client = boto3.client
      monkeypatch.setattr(
        picture_app.boto3, 'client', lambda name, **kwargs: cloudfront if name == 'cloudfront' else real_client(name, **kwargs))
      for color in [(255, 0, 0), (0, 0, 255)]:
        s3.delete_object(Bucket='images', Key=f'{self.BGG_ID}.png') # manage_events does this before a refresh
        self.refresh(monkeypatch, color)
        saved = Image.open(io.BytesIO(s3.get_object(Bucket='images', Key=f'{self.BGG_ID}.png')['Body'].read()))
        assert saved.convert('RGB').getpixel((50, 50)) == color
      references = [c.kwargs['InvalidationBatch']['CallerReference'] for c in cloudfront.create_invalidation.call_args_list]
      assert len(references) == len(set(references)) == 2


def test_digest_escapes_log_lines():
  body = digest_app.build_html_digest({'/aws/lambda/example': ['ERROR <a href="https://bad.example">click</a> & more']}, '2030-01-01')
  assert '<a href' not in body
  assert 'ERROR &lt;a href=&quot;https://bad.example&quot;&gt;click&lt;/a&gt; &amp; more' in body


def test_digest_shortens_before_escaping():
  # The other way round could cut an escaped character in half
  body = digest_app.build_html_digest({'/aws/lambda/example': ['<' * 400]}, '2030-01-01')
  assert '&lt;' * 300 + '</code>' in body


@pytest.mark.parametrize('weekday, lines, subject', [
  ('2030-01-03', ['ERROR one'], '[test] Daily Ops Digest — 2030-01-03 (5 issues)'),
  ('2030-01-04', [], '[test] Weekly All Clear — 2030-01-04'),
])
def test_digest_is_sent(monkeypatch, weekday, lines, subject):
  monkeypatch.setattr(digest_app, 'check_ranks_age', lambda now: [])
  sent = Mock()
  monkeypatch.setattr(digest_app, 'send_email', sent)
  monkeypatch.setattr(digest_app, 'query_log_group', lambda *args: lines)
  monkeypatch.setattr(digest_app, 'datetime', SimpleNamespace(
    now=lambda tz: __import__('datetime').datetime.fromisoformat(f'{weekday}T18:00:00+00:00')))
  assert digest_app.lambda_handler({}, None) == {'statusCode': 200}
  sent.assert_called_once()
  assert sent.call_args.args[0] == subject
  assert sent.call_args.args[1].startswith('<html>')
