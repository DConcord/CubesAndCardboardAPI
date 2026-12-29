"""Checks bgg_search/boardgames_ranks.csv, so a truncated or changed BGG download is caught before it is deployed.

To check a new download before copying it into bgg_search:

  BGG_RANKS_CSV=/tmp/ranks_test.csv python -m pytest tests/unit/test_bgg_ranks.py
"""
import csv
import os
from pathlib import Path

import pytest

CSV_PATH = Path(os.environ.get('BGG_RANKS_CSV') or Path(__file__).parents[2] / 'bgg_search' / 'boardgames_ranks.csv')
COLUMNS = [
  'id', 'name', 'yearpublished', 'rank', 'bayesaverage', 'average', 'usersrated', 'is_expansion',
  'abstracts_rank', 'cgs_rank', 'childrensgames_rank', 'familygames_rank', 'partygames_rank',
  'strategygames_rank', 'thematic_rank', 'wargames_rank',
]
# BGG had 175,966 games, 30,437 of them ranked, in April 2026. The list grows, so far fewer means a partial download
MIN_GAMES = 170_000
MIN_RANKED = 29_000
# Popular games of different ages, in lower case because BGG can change a name's capitals
KNOWN_GAMES = {'13': 'catan', '822': 'carcassonne', '174430': 'gloomhaven', '224517': 'brass: birmingham', '342942': 'ark nova'}


@pytest.fixture(scope='module')
def rows():
  with open(CSV_PATH, newline='', encoding='utf-8') as file:
    return list(csv.DictReader(file, strict=True))


def bad_ids(rows, is_valid):
  """The first few ids that fail, so a failure does not print the whole file."""
  def fails(row):
    try:
      return not is_valid(row)
    except (TypeError, ValueError):
      return True
  return [row['id'] for row in rows if fails(row)][:5]


def test_columns():
  with open(CSV_PATH, newline='', encoding='utf-8') as file:
    assert next(csv.reader(file)) == COLUMNS


def test_every_row_is_complete(rows):
  # DictReader uses a None key for extra values, and None values for missing ones
  assert bad_ids(rows, lambda row: None not in row and None not in row.values()) == []


def test_is_not_truncated(rows):
  assert len(rows) >= MIN_GAMES
  assert sum(row['rank'] != '0' for row in rows) >= MIN_RANKED


def test_ids_are_unique_numbers(rows):
  assert bad_ids(rows, lambda row: row['id'].isdecimal() and int(row['id']) > 0) == []
  assert len({row['id'] for row in rows}) == len(rows)


def test_every_game_has_a_name(rows):
  assert bad_ids(rows, lambda row: row['name'].strip()) == []


def test_values_are_in_range(rows):
  assert bad_ids(rows, lambda row: isinstance(int(row['yearpublished']), int)) == []
  assert bad_ids(rows, lambda row: 0 <= float(row['average']) <= 10) == []
  assert bad_ids(rows, lambda row: 0 <= float(row['bayesaverage']) <= 10) == []
  assert bad_ids(rows, lambda row: int(row['usersrated']) >= 0) == []
  assert bad_ids(rows, lambda row: row['is_expansion'] in ('0', '1')) == []


def test_ranks_have_no_gaps_and_best_games_come_first(rows):
  # Search returns the first five matches in file order, so the order matters
  ranks = [int(row['rank']) for row in rows if row['rank'] != '0']
  wrong = [(expected, rank) for expected, rank in enumerate(ranks, 1) if expected != rank]
  assert wrong[:5] == []


def test_known_games_are_present(rows):
  names = {row['id']: row['name'].lower() for row in rows if row['id'] in KNOWN_GAMES}
  assert names == KNOWN_GAMES
