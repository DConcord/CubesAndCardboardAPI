"""Checks a BGG rankings file. Used before a new download replaces the live file, and on the copy bundled with bgg_search."""
import csv
import io

COLUMNS = [
  'id', 'name', 'yearpublished', 'rank', 'bayesaverage', 'average', 'usersrated', 'is_expansion',
  'abstracts_rank', 'cgs_rank', 'childrensgames_rank', 'familygames_rank', 'partygames_rank',
  'strategygames_rank', 'thematic_rank', 'wargames_rank',
]
# BGG had 175,966 games, 30,437 of them ranked, in April 2026. The list grows, so far fewer means a partial download
MIN_GAMES = 170_000
MIN_RANKED = 29_000
# The list loses a few games when BGG merges duplicates, but never this many
MIN_SHARE_OF_PREVIOUS = 0.98
# Popular games of different ages. Their ids never change. One may be missing or renamed without stopping updates
KNOWN_GAMES = {
  '13': 'catan', '822': 'carcassonne', '174430': 'gloomhaven', '224517': 'brass: birmingham', '342942': 'ark nova',
}


def _failing_ids(rows, is_valid):
  """The first few ids that fail, so a report does not list the whole file."""
  failing = []
  for row in rows:
    try:
      valid = is_valid(row)
    except (TypeError, ValueError):
      valid = False
    if not valid:
      failing.append(str(row['id'])[:20])
      if len(failing) == 5:
        break
  return failing


def validate(content, previous_games=None):
  """Returns (problems, counts). The file is only safe to use if problems is empty."""
  try:
    # DictReader uses a None key for extra values, and None values for missing ones
    reader = csv.DictReader(io.TextIOWrapper(io.BytesIO(content), encoding='utf-8', newline=''), strict=True)
    if reader.fieldnames != COLUMNS:
      return [f'unexpected columns: {str(reader.fieldnames)[:300]}'], {}
    rows = list(reader)
  except (UnicodeDecodeError, csv.Error) as e:
    return [f'not a readable CSV file: {type(e).__name__}'], {}

  problems = []

  def check(description, is_valid):
    failing = _failing_ids(rows, is_valid)
    if failing:
      problems.append(f'{description}: ids {", ".join(failing)}')

  check('incomplete rows', lambda row: None not in row and None not in row.values())
  if problems:
    return problems, {}
  check('invalid id', lambda row: row['id'].isdecimal() and int(row['id']) > 0)
  check('no name', lambda row: row['name'].strip())
  check('invalid yearpublished', lambda row: isinstance(int(row['yearpublished']), int))
  check('invalid average', lambda row: 0 <= float(row['average']) <= 10)
  check('invalid bayesaverage', lambda row: 0 <= float(row['bayesaverage']) <= 10)
  check('invalid usersrated', lambda row: int(row['usersrated']) >= 0)
  check('invalid is_expansion', lambda row: row['is_expansion'] in ('0', '1'))
  if len({row['id'] for row in rows}) != len(rows):
    problems.append('some ids appear more than once')

  # Search returns the first five matches in file order, so the best games must come first
  ranks = [row['rank'] for row in rows if row['rank'] != '0']
  wrong = next((i for i, rank in enumerate(ranks, 1) if rank != str(i)), None)
  if wrong:
    problems.append(f'ranks have a gap or are out of order at rank {wrong}')

  counts = {'games': len(rows), 'ranked': len(ranks)}
  if len(rows) < MIN_GAMES:
    problems.append(f'only {len(rows)} games, expected at least {MIN_GAMES}')
  if len(ranks) < MIN_RANKED:
    problems.append(f'only {len(ranks)} ranked games, expected at least {MIN_RANKED}')
  if previous_games and len(rows) < previous_games * MIN_SHARE_OF_PREVIOUS:
    problems.append(f'only {len(rows)} games, but the current file has {previous_games}')

  names = {row['id']: row['name'].lower() for row in rows if row['id'] in KNOWN_GAMES}
  different = [game for game, name in KNOWN_GAMES.items() if names.get(game) != name]
  if len(different) > 1:
    problems.append(f'well-known games are missing or have another name: ids {", ".join(different)}')
  return problems, counts
