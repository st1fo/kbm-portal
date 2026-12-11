"""Excel-like month: odometer readings, FillCounter settings per vehicle; trips the wizard saved with a real
destination become fixed (only city trips stay estimates that a recalculation may replace)."""
from datetime import date, timedelta

from alembic import op
import sqlalchemy as sa

revision = 'e4b9c2d71a50'
down_revision = 'd8f3a61c2e07'
branch_labels = None
depends_on = None

CITY = {'mesto', 'po meste', 'v meste', 'žilina', 'zilina'}


def upgrade():
    op.create_table('odometer_readings',
        sa.Column('vehicle_id', sa.Integer(), sa.ForeignKey('vehicles.id'), primary_key=True),
        sa.Column('day', sa.Date(), primary_key=True),
        sa.Column('odo', sa.Integer(), nullable=False),
        sa.CheckConstraint('odo >= 0'))
    with op.batch_alter_table('vehicles') as batch:
        batch.add_column(sa.Column('long_trip_chance', sa.Numeric(24, 10), nullable=False, server_default='0.1'))
        batch.add_column(sa.Column('city_spread', sa.Numeric(24, 10), nullable=False, server_default='0.3'))
        batch.add_column(sa.Column('city_share', sa.Numeric(24, 10), nullable=False, server_default='0.7'))
    db = op.get_bind()
    for vehicle_id, lock in db.execute(sa.text('SELECT id, imported_lock FROM vehicles')).all():
        closed = db.execute(sa.text('SELECT max(month) FROM monthly_closings WHERE vehicle_id = :v'), {'v': vehicle_id}).scalar()
        if isinstance(closed, str):
            closed = date.fromisoformat(closed)
        if isinstance(lock, str):
            lock = date.fromisoformat(lock)
        ends = [d for d in (closed and date(closed.year + (closed.month == 12), closed.month % 12 + 1, 1) - timedelta(days=1), lock) if d]
        frozen = max(ends) if ends else date.min
        rows = db.execute(sa.text('SELECT id, destination FROM trips WHERE vehicle_id = :v AND day > :d AND draft_id IS NOT NULL'),
                          {'v': vehicle_id, 'd': frozen}).all()
        fixed = [row.id for row in rows if (row.destination or '').strip().casefold() not in CITY]
        for trip_id in fixed:
            db.execute(sa.text('UPDATE trips SET estimated = :f WHERE id = :i'), {'f': False, 'i': trip_id})


def downgrade():
    with op.batch_alter_table('vehicles') as batch:
        batch.drop_column('city_share')
        batch.drop_column('city_spread')
        batch.drop_column('long_trip_chance')
    op.drop_table('odometer_readings')
