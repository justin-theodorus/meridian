"""Ledger accounts, immutable Journal entries that sum to zero per Asset, and positions.

Every Account-scoped table has row-level security from the start (ADR 0010). The Account that owns
a row is `owner_account_id`, to tell it from a Ledger account.
"""

from alembic import op

from meridian.bus import CREATE_PROCESSED_EVENTS

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute(CREATE_PROCESSED_EVENTS)
    op.execute(
        """
        CREATE TABLE ledger_accounts (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            owner_account_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN (
                'holding', 'fee', 'realized_pnl', 'trading_clearing', 'fx_clearing', 'funding')),
            asset text NOT NULL,
            UNIQUE (owner_account_id, kind, asset),
            UNIQUE (id, owner_account_id, asset)
        );

        CREATE TABLE journal_entries (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            owner_account_id uuid NOT NULL,
            source_event_id uuid NOT NULL UNIQUE,
            kind text NOT NULL CHECK (kind IN (
                'fill', 'fee', 'cash_movement', 'fx_conversion', 'venue_grant', 'venue_reset',
                'reversal')),
            venue text,
            venue_fill_id text,
            created_by text NOT NULL,
            occurred_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            -- Lets the check below refuse Postings that are added once the entry is committed.
            created_in xid8 NOT NULL DEFAULT pg_current_xact_id(),
            UNIQUE (id, owner_account_id),
            UNIQUE (venue, venue_fill_id),
            CHECK (kind <> 'fill' OR (venue IS NOT NULL AND venue_fill_id IS NOT NULL))
        );
        CREATE INDEX ON journal_entries (owner_account_id, id);

        CREATE TABLE postings (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            entry_id bigint NOT NULL,
            ledger_account_id bigint NOT NULL,
            owner_account_id uuid NOT NULL,
            asset text NOT NULL,
            amount numeric NOT NULL CHECK (amount <> 0),
            FOREIGN KEY (entry_id, owner_account_id)
                REFERENCES journal_entries (id, owner_account_id),
            FOREIGN KEY (ledger_account_id, owner_account_id, asset)
                REFERENCES ledger_accounts (id, owner_account_id, asset)
        );
        CREATE INDEX ON postings (entry_id);
        CREATE INDEX ON postings (ledger_account_id);

        -- Kept beside the entries because Average cost depends on every fill before it.
        CREATE TABLE positions (
            owner_account_id uuid NOT NULL,
            symbol text NOT NULL,
            quantity numeric NOT NULL,
            cost numeric NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (owner_account_id, symbol),
            CHECK (quantity <> 0 OR cost = 0)
        );
        """
    )
    op.execute(
        """
        -- Runs as the owner: with its caller's rights it would miss an entry whose Account is no
        -- longer in scope at commit.
        CREATE FUNCTION check_journal_entry(checked_id bigint) RETURNS void
            LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = '' AS $$
        BEGIN
            IF NOT EXISTS (SELECT FROM public.postings WHERE entry_id = checked_id) THEN
                RAISE EXCEPTION 'Journal entry % has no Postings', checked_id
                    USING ERRCODE = 'check_violation';
            END IF;
            IF EXISTS (SELECT FROM public.postings WHERE entry_id = checked_id
                       GROUP BY asset HAVING sum(amount) <> 0) THEN
                RAISE EXCEPTION 'Journal entry % does not sum to zero per Asset', checked_id
                    USING ERRCODE = 'check_violation';
            END IF;
            IF EXISTS (SELECT FROM public.journal_entries
                       WHERE id = checked_id AND created_in <> pg_current_xact_id()) THEN
                RAISE EXCEPTION 'Journal entry % is already committed', checked_id
                    USING ERRCODE = 'check_violation';
            END IF;
        END $$;

        REVOKE EXECUTE ON FUNCTION check_journal_entry(bigint) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION check_journal_entry(bigint) TO ledger_app;

        CREATE FUNCTION check_new_entry() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN PERFORM public.check_journal_entry(NEW.id); RETURN NULL; END $$;
        CREATE FUNCTION check_new_posting() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN PERFORM public.check_journal_entry(NEW.entry_id); RETURN NULL; END $$;
        CREATE CONSTRAINT TRIGGER entry_sums_to_zero AFTER INSERT ON journal_entries
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_new_entry();
        CREATE CONSTRAINT TRIGGER entry_sums_to_zero AFTER INSERT ON postings
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_new_posting();

        CREATE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% are immutable; book a reversing entry', TG_TABLE_NAME;
        END $$;
        CREATE TRIGGER immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON journal_entries
            FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
        CREATE TRIGGER immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON postings
            FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
        """
    )
    op.execute(
        """
        CREATE FUNCTION current_account_id() RETURNS uuid LANGUAGE sql STABLE
            RETURN nullif(current_setting('meridian.account_id', true), '')::uuid;

        ALTER TABLE ledger_accounts ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON ledger_accounts TO ledger_app
            USING (owner_account_id = current_account_id());
        ALTER TABLE journal_entries ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON journal_entries TO ledger_app
            USING (owner_account_id = current_account_id());
        ALTER TABLE postings ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON postings TO ledger_app
            USING (owner_account_id = current_account_id());
        ALTER TABLE positions ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON positions TO ledger_app
            USING (owner_account_id = current_account_id());

        GRANT SELECT, INSERT ON processed_events, ledger_accounts, postings TO ledger_app;
        -- Not created_in, which would let an entry claim to be from a later transaction.
        GRANT SELECT, INSERT (owner_account_id, source_event_id, kind, venue, venue_fill_id,
                              created_by, occurred_at)
            ON journal_entries TO ledger_app;
        GRANT SELECT, INSERT, UPDATE (quantity, cost, updated_at) ON positions TO ledger_app;
        """
    )
