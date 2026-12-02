"""Fixed-point trial drawing on an uncut course original.

A trial records one reserved stroke and two right-piece placements.  Each
placement gets its own fixed preview frame.  Confirming a placement performs
the real cut/move and registers the trial stroke exactly once on the actual
right piece.
"""
from dataclasses import dataclass
import json

from canvas.cutting import arrange_work
from canvas.grid import normalize_cells, require_integer
from canvas.material import (
    MaterialCell, MaterialPiece, WorkMaterial, read_work_bounds, read_work_material,
)
from lesson.storage import ConflictError
from projection.history import record_frame
from projection.publication import publish_current_frame
from projection.render import render_work


# The whole service uses one announced policy.  With ``keep_both`` any new
# stroke that would invalidate either still-available placement is refused
# atomically, so both cases are protected.
POLICY = 'keep_both'

TRIAL_BASE = 10 ** 9

TRIAL_SCHEMA = '''
CREATE TABLE IF NOT EXISTS trial_orders (
    trial_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL UNIQUE REFERENCES works(work_id),
    course_id TEXT NOT NULL REFERENCES lessons(course_id),
    stroke_id TEXT NOT NULL,
    layer INTEGER NOT NULL,
    cells TEXT NOT NULL,
    cut_x INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending', 'chosen')),
    chosen_dx INTEGER,
    formal_frame_id INTEGER
);
CREATE TABLE IF NOT EXISTS trial_options (
    trial_id TEXT NOT NULL REFERENCES trial_orders(trial_id),
    position INTEGER NOT NULL,
    dx INTEGER NOT NULL,
    frame_id INTEGER NOT NULL REFERENCES frames(frame_id),
    available INTEGER NOT NULL DEFAULT 1,
    reason TEXT,
    PRIMARY KEY (trial_id, position)
);
CREATE TABLE IF NOT EXISTS trial_frames (
    frame_id INTEGER PRIMARY KEY REFERENCES frames(frame_id),
    trial_id TEXT NOT NULL REFERENCES trial_orders(trial_id)
);
'''


@dataclass(frozen=True)
class TrialOption:
    position: int
    dx: int
    frame_id: int
    available: bool
    reason: str | None

    def payload(self):
        return {
            'dx': self.dx, 'frame_id': self.frame_id,
            'available': self.available, 'reason': self.reason,
        }


@dataclass(frozen=True)
class TrialOrder:
    trial_id: str
    work_id: str
    course_id: str
    stroke_id: str
    layer: int
    cells: tuple[tuple[int, int], ...]
    cut_x: int
    state: str
    chosen_dx: int | None
    formal_frame_id: int | None
    options: tuple[TrialOption, ...]

    def payload(self):
        result = {
            'trial_id': self.trial_id, 'work_id': self.work_id,
            'state': self.state, 'policy': POLICY,
            'options': [option.payload() for option in self.options],
        }
        if self.state == 'chosen':
            result['dx'] = self.chosen_dx
            result['frame_id'] = self.formal_frame_id
        return result


def read_trial_frame(db, frame_id):
    """Return the trial id owning a fixed preview frame, or ``None``."""
    row = db.execute(
        'SELECT trial_id FROM trial_frames WHERE frame_id = ?', (str(frame_id),)
    ).fetchone()
    return None if row is None else row['trial_id']


def _parse_dxs(raw):
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise ValueError('dxs must contain exactly two placements')
    first = require_integer(raw[0], 'dx')
    second = require_integer(raw[1], 'dx')
    if first == second:
        raise ValueError('dxs must contain two different placements')
    return first, second


def _option_rows(db, trial_id):
    return db.execute(
        '''SELECT position, dx, frame_id, available, reason FROM trial_options
           WHERE trial_id = ? ORDER BY position''', (trial_id,),
    ).fetchall()


def _order_from_row(db, row):
    options = tuple(
        TrialOption(option['position'], option['dx'], option['frame_id'],
                    bool(option['available']), option['reason'])
        for option in _option_rows(db, row['trial_id'])
    )
    return TrialOrder(
        row['trial_id'], row['work_id'], row['course_id'], row['stroke_id'],
        row['layer'], tuple(tuple(cell) for cell in json.loads(row['cells'])),
        row['cut_x'], row['state'], row['chosen_dx'], row['formal_frame_id'], options,
    )


def read_trial(db, trial_id):
    row = db.execute('SELECT * FROM trial_orders WHERE trial_id = ?', (trial_id,)).fetchone()
    if row is None:
        raise LookupError('unknown trial')
    return _order_from_row(db, row)


def pending_trial_for_work(db, work_id):
    row = db.execute(
        "SELECT * FROM trial_orders WHERE work_id = ? AND state = 'pending'", (work_id,)
    ).fetchone()
    if row is None:
        return None
    return _order_from_row(db, row)


def trial_status(db, trial_id):
    return read_trial(db, trial_id).payload()


def _layout(material, cut_x, trial_cells, stroke_id, layer, dx, candidate=None):
    """Lay the uncut work out as cut pieces for one right-piece offset.

    ``candidate`` is an optional ``(cells, stroke_id, layer)`` stroke that the
    caller wants to paint while the trial is pending.  At confirmation the
    trial stroke is the newest paint, so it is ordered after the candidate.
    ``None`` is returned when any material would leave the workspace or when
    the trial stroke would not be the visible material in one of its cells.
    """
    bounds = material.bounds
    highest = max((cell.paint_order for cell in material.cells), default=0)
    cells = []
    for cell in material.cells:
        right = cell.x >= cut_x
        piece_id = 'right' if right else 'left'
        local_x = cell.x
        x = local_x + dx if right else local_x
        if not bounds.contains(x, cell.y):
            return None
        cells.append(MaterialCell(
            cell.cell_id, piece_id, cell.stroke_id, local_x, cell.y,
            x, cell.y, cell.layer, cell.paint_order,
        ))
    if candidate is not None:
        candidate_cells, candidate_id, candidate_layer = candidate
        for index, (x, y) in enumerate(candidate_cells):
            right = x >= cut_x
            piece_id = 'right' if right else 'left'
            shown = x + dx if right else x
            if not bounds.contains(shown, y):
                return None
            cells.append(MaterialCell(
                TRIAL_BASE * 2 + index, piece_id, candidate_id, x, y,
                shown, y, candidate_layer, highest + 1,
            ))
    trial_order = highest + (2 if candidate is not None else 1)
    for index, (x, y) in enumerate(trial_cells):
        local_x = x - dx
        if not cut_x <= local_x < bounds.width:
            return None
        cells.append(MaterialCell(
            TRIAL_BASE + index, 'right', stroke_id, local_x, y, x, y, layer, trial_order,
        ))
    placement = (MaterialPiece('left', 0, 0), MaterialPiece('right', dx, 0))
    arranged = WorkMaterial(material.work_id, bounds, placement, tuple(cells))
    visible = {(cell.x, cell.y): cell for cell in render_work(arranged).visible}
    for x, y in trial_cells:
        top = visible.get((x, y))
        if top is None or top.stroke_id != stroke_id:
            return None
    return arranged


def register_trial(db, work_id, trial_id, stroke_id, layer, raw_cells, cut_x, raw_dxs):
    row = db.execute('SELECT course_id, kind FROM works WHERE work_id = ?', (work_id,)).fetchone()
    if row is None:
        raise LookupError('unknown work')
    require_integer(layer, 'layer')
    require_integer(cut_x, 'cut_x')
    dxs = _parse_dxs(raw_dxs)
    if row['kind'] != 'original':
        raise ConflictError('a trial requires a course original')
    material = read_work_material(db, work_id)
    if tuple(piece.piece_id for piece in material.pieces) != ('sheet',):
        raise ConflictError('the work already has a piece arrangement')
    if not 0 < cut_x < material.bounds.width:
        raise ValueError('cut must fall strictly inside the workspace')
    cells = normalize_cells(raw_cells, material.bounds)
    if db.execute('SELECT 1 FROM trial_orders WHERE trial_id = ?', (trial_id,)).fetchone():
        raise ConflictError('trial number already exists')
    if db.execute('SELECT 1 FROM trial_orders WHERE work_id = ?', (work_id,)).fetchone():
        raise ConflictError('the work already has a trial')
    if db.execute(
        'SELECT 1 FROM strokes WHERE work_id = ? AND stroke_id = ?', (work_id, stroke_id)
    ).fetchone():
        raise ConflictError('stroke number already exists in this work')
    arrangements = []
    for dx in dxs:
        arranged = _layout(material, cut_x, cells, stroke_id, layer, dx)
        if arranged is None:
            raise ConflictError(f'placement {dx} cannot be realized')
        arrangements.append((dx, arranged))
    db.execute(
        '''INSERT INTO trial_orders
           (trial_id, work_id, course_id, stroke_id, layer, cells, cut_x, state)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')''',
        (trial_id, work_id, row['course_id'], stroke_id, layer,
         json.dumps([list(cell) for cell in cells]), cut_x),
    )
    for position, (dx, arranged) in enumerate(arrangements):
        frame = record_frame(db, row['course_id'], render_work(arranged))
        db.execute(
            '''INSERT INTO trial_options(trial_id, position, dx, frame_id, available)
               VALUES (?, ?, ?, ?, 1)''',
            (trial_id, position, dx, frame.frame_id),
        )
        db.execute(
            'INSERT INTO trial_frames(frame_id, trial_id) VALUES (?, ?)',
            (frame.frame_id, trial_id),
        )
    return trial_status(db, trial_id)


def guard_paint(db, work_id, stroke_id, raw_cells, layer):
    """Refuse a paint that would invalidate a placement of a pending trial."""
    order = pending_trial_for_work(db, work_id)
    if order is None:
        return
    bounds = read_work_bounds(db, work_id)
    cells = normalize_cells(raw_cells, bounds)
    require_integer(layer, 'layer')
    if stroke_id == order.stroke_id:
        raise ConflictError('stroke number is reserved by the pending trial')
    material = read_work_material(db, work_id)
    for option in order.options:
        if not option.available:
            continue
        if _layout(material, order.cut_x, order.cells, order.stroke_id, order.layer,
                   option.dx, candidate=(cells, stroke_id, layer)) is None:
            raise ConflictError('the stroke would invalidate a pending trial placement')


def guard_arrange(db, work_id):
    if pending_trial_for_work(db, work_id) is not None:
        raise ConflictError('a trial is pending for this work')


def _record_trial_stroke(db, order, dx):
    highest = db.execute(
        'SELECT COALESCE(MAX(paint_order), 0) FROM strokes WHERE work_id = ?', (order.work_id,)
    ).fetchone()[0]
    db.execute(
        'INSERT INTO strokes(work_id, stroke_id, layer, paint_order) VALUES (?, ?, ?, ?)',
        (order.work_id, order.stroke_id, str(order.layer), highest + 1),
    )
    db.executemany(
        '''INSERT INTO material_cells(work_id, piece_id, stroke_id, local_x, local_y)
           VALUES (?, 'right', ?, ?, ?)''',
        ((order.work_id, order.stroke_id, x - dx, y) for x, y in order.cells),
    )


def choose_trial(db, trial_id, dx):
    require_integer(dx, 'dx')
    order = read_trial(db, trial_id)
    if order.state == 'chosen':
        if order.chosen_dx != dx:
            raise ConflictError('the trial is already confirmed with another placement')
        return {
            'trial_id': order.trial_id, 'work_id': order.work_id,
            'dx': order.chosen_dx, 'frame_id': order.formal_frame_id,
        }
    option = next((item for item in order.options if item.dx == dx), None)
    if option is None:
        raise ConflictError('dx is not a registered placement of this trial')
    if not option.available:
        raise ConflictError(option.reason or 'placement is no longer available')
    material = read_work_material(db, order.work_id)
    if tuple(piece.piece_id for piece in material.pieces) != ('sheet',):
        raise ConflictError('the work already has a piece arrangement')
    if _layout(material, order.cut_x, order.cells, order.stroke_id, order.layer, dx) is None:
        raise ConflictError('placement cannot be realized')
    arrange_work(db, order.work_id, order.cut_x, dx, 0)
    _record_trial_stroke(db, order, dx)
    frame = publish_current_frame(db, order.course_id, order.work_id)
    db.execute(
        '''UPDATE trial_orders SET state = 'chosen', chosen_dx = ?, formal_frame_id = ?
           WHERE trial_id = ?''', (dx, frame.frame_id, trial_id),
    )
    db.execute(
        '''UPDATE trial_options SET available = 0,
                   reason = 'the trial was confirmed with another placement'
           WHERE trial_id = ? AND dx != ?''', (trial_id, dx),
    )
    return {
        'trial_id': trial_id, 'work_id': order.work_id,
        'dx': dx, 'frame_id': frame.frame_id,
    }
