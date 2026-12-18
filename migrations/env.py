import os

from alembic import context
from sqlalchemy import create_engine, pool

from tudasudavpn.admin_drafts import drafts
from tudasudavpn.bot_store import metadata as bot_metadata
from tudasudavpn.broadcasts import campaigns
from tudasudavpn.content import content_items
from tudasudavpn.control_store import metadata as control_metadata
from tudasudavpn.customer_admin import access_events
from tudasudavpn.finance import expenses
from tudasudavpn.fulfillment import metadata as fulfillment_metadata
from tudasudavpn.lava_billing import attempts
from tudasudavpn.notices import rules
from tudasudavpn.payments import orders
from tudasudavpn.promotions import promotions
from tudasudavpn.referrals import awards
from tudasudavpn.subscription_links import links
from tudasudavpn.support import tickets
from tudasudavpn.trials import trials

assert orders.metadata is bot_metadata and access_events.metadata is bot_metadata
assert attempts.metadata is bot_metadata
assert campaigns.metadata is bot_metadata
assert rules.metadata is bot_metadata
assert trials.metadata is bot_metadata
assert expenses.metadata is bot_metadata
assert tickets.metadata is bot_metadata
assert content_items.metadata is bot_metadata
assert links.metadata is bot_metadata
assert promotions.metadata is bot_metadata
assert awards.metadata is bot_metadata
assert drafts.metadata is bot_metadata
metadata = [control_metadata, bot_metadata, fulfillment_metadata]

url = os.environ["DATABASE_URL"]
if context.is_offline_mode():
    context.configure(url=url, target_metadata=metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(url, poolclass=pool.NullPool, hide_parameters=True)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()
