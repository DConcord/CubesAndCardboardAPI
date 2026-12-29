"""Tests scripts/set_log_retention.py with a fake AWS."""
import boto3
import pytest
from moto import mock_aws

from scripts import set_log_retention as script

HISTORY = '/aws/lambda/manage_events_prod'
ALERTS = [f'/aws/lambda/rsvp_alerts_{mode}' for mode in ('prod', 'dev', 'sandbox')]
OTHERS = ['/aws/lambda/manage_events_dev', '/aws/lambda/NewFunction_prod', 'API-Gateway-Execution-Logs_abc/Staging']


@pytest.fixture
def logs(monkeypatch):
  with mock_aws():
    monkeypatch.setattr(script, 'ACCOUNT', '123456789012')  # moto's account
    client = boto3.client('logs', region_name=script.REGION)
    for name in [HISTORY, *ALERTS, *OTHERS]:
      client.create_log_group(logGroupName=name)
    yield client


def limits(logs):
  return {group['logGroupName']: group.get('retentionInDays') for group in script.get_groups(logs)}


def test_sets_the_agreed_limits(logs):
  script.main(['--apply'])
  assert limits(logs) == {HISTORY: 2557, **{name: 90 for name in ALERTS}, **{name: 365 for name in OTHERS}}


def test_preview_changes_nothing(logs, capsys):
  script.main([])
  assert set(limits(logs).values()) == {None}
  assert 'Nothing was changed' in capsys.readouterr().out


def test_second_run_has_nothing_to_change(logs, capsys):
  script.main(['--apply'])
  capsys.readouterr()
  script.main(['--apply'])
  assert ' 0 to change' in capsys.readouterr().out


def test_refuses_another_account(logs, monkeypatch):
  monkeypatch.setattr(script, 'ACCOUNT', '000000000000')
  with pytest.raises(SystemExit):
    script.main(['--apply'])
  assert set(limits(logs).values()) == {None}


def test_stops_if_a_named_group_is_missing(logs):
  """A renamed activity log would otherwise get the one-year limit and lose its history."""
  logs.delete_log_group(logGroupName=HISTORY)
  with pytest.raises(SystemExit):
    script.main(['--apply'])
  assert set(limits(logs).values()) == {None}
