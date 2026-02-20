# =============================================================================
# models.py — FairShare Database Models
# =============================================================================
# This file defines all SQLAlchemy ORM models. Each Python class maps to a
# database table. Each class attribute maps to a column in that table.
#
# IMPORT STRATEGY (avoiding circular imports):
# ┌─────────┐   creates db    ┌────────────┐   imports db   ┌───────────┐
# │  app.py │ ──────────────▶ │ SQLAlchemy │ ◀────────────  │ models.py │
# └─────────┘                 └────────────┘                └───────────┘
#   app.py then imports models AFTER db exists → no circular import
#
# RELATIONSHIP STYLE: We use back_populates (not backref) throughout.
# back_populates = explicit on BOTH sides → easier to read and debug.
# backref = implicit, auto-generates reverse → "magic", not recommended in 2.0+
# =============================================================================

import enum
from datetime import datetime, timezone

# We import 'db' from app.py. By the time models.py is imported,
# app.py has already executed and 'db' exists in the app module.
from extensions import db


# =============================================================================
# SECTION 1: ENUMERATIONS
# =============================================================================

class SplitType(enum.Enum):
    """
    Defines HOW an expense's total amount is divided among group members.
    
    Storing this as a Python Enum (not a plain string) gives us:
      - Type safety: only valid values can be stored
      - IDE autocomplete: SplitType.EQUAL instead of "equal"
      - Readability: self-documenting code
    
    We'll use all three types in Step 5 (Advanced Features):
      EQUAL      → divide total by number of members, everyone pays the same
      UNEQUAL    → each person's exact share is specified manually
      PERCENTAGE → each person's share is given as a percentage (must sum to 100)
    """
    EQUAL      = "equal"
    UNEQUAL    = "unequal"
    PERCENTAGE = "percentage"


# =============================================================================
# SECTION 2: ASSOCIATION OBJECT — GroupMember
# =============================================================================

class GroupMember(db.Model):
    """
    Represents the many-to-many relationship between Users and Groups.
    
    WHY an Association Object instead of a simple db.Table()?
    ─────────────────────────────────────────────────────────
    A plain association table can only store the two foreign keys.
    We need extra columns: 'role' and 'joined_at'.
    So we promote the join table into a full model class.
    
    Composite Primary Key: (user_id, group_id) together must be unique.
    This prevents a user from being added to the same group twice.
    """
    __tablename__ = 'group_members'

    # Composite primary key — the combination must be unique
    user_id  = db.Column(db.Integer, db.ForeignKey('users.id'),  primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey('groups.id'), primary_key=True)

    # When did this user join the group?
    # lambda: ensures the timestamp is computed at INSERT time,
    # not at class-definition time (a common Python gotcha with mutable defaults)
    joined_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    # Role within the group — 'admin' can add/remove members, 'member' cannot
    # Default is 'member'; the creator of a group gets 'admin' (set in our route)
    role = db.Column(db.String(20), default='member', nullable=False)

    # --- Relationships ---
    # These let us write: membership.user.name  OR  membership.group.name
    # back_populates must match the attribute name on the OTHER side of the link
    user  = db.relationship('User',  back_populates='group_memberships')
    group = db.relationship('Group', back_populates='memberships')

    def __repr__(self):
        return f'<GroupMember user={self.user_id} group={self.group_id} role={self.role}>'

# =============================================================================
# SECTION 2.5: GROUP INVITE MODEL (for email invitations to groups, Step 5)
# =============================================================================


class GroupInvite(db.Model):
    """
    Represents an email invited to a group that may or may not
    correspond to a registered user yet.

    When someone signs up with that email later, we can attach them to
    the group automatically in a future enhancement.
    """
    __tablename__ = 'group_invites'

    id        = db.Column(db.Integer, primary_key=True)
    group_id  = db.Column(db.Integer, db.ForeignKey('groups.id'), nullable=False)
    email     = db.Column(db.String(200), nullable=False)
    invited_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)

    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    group      = db.relationship('Group', back_populates='invites')
    inviter    = db.relationship('User')

    def __repr__(self):
        return f'<GroupInvite group={self.group_id} email={self.email}>'

# =============================================================================
# SECTION 3: USER MODEL
# =============================================================================

class User(db.Model):
    """
    A FairShare user, authenticated via Google OAuth.
    
    Moved here from app.py so all models live in one place.
    We've added 'created_at' and expanded the relationships.
    """
    __tablename__ = 'users'

    id        = db.Column(db.Integer, primary_key=True)
    google_id = db.Column(db.String(200), unique=True, nullable=False)
    name      = db.Column(db.String(200), nullable=False)
    email     = db.Column(db.String(200), unique=True, nullable=False)
    avatar    = db.Column(db.String(500), nullable=True)
    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    # ── Relationships ──────────────────────────────────────────────────────
    
    # All GroupMember rows for this user (their group memberships)
    # cascade='all, delete-orphan' means: if this User is deleted,
    # automatically delete all their GroupMember rows too.
    group_memberships = db.relationship(
        'GroupMember',
        back_populates='user',
        cascade='all, delete-orphan'
    )

    # Groups this user CREATED (one-to-many: user → groups)
    # foreign_keys is required here because Group has TWO FK columns pointing
    # at users (created_by), and SQLAlchemy can't guess which one to use.
    created_groups = db.relationship(
        'Group',
        back_populates='creator',
        foreign_keys='Group.created_by'
    )

    # All Expense rows where this user is the one who PAID
    paid_expenses = db.relationship(
        'Expense',
        back_populates='payer',
        foreign_keys='Expense.paid_by'
    )

    # All Split rows that involve this user (what they owe or are owed)
    splits = db.relationship(
        'Split',
        back_populates='user',
        cascade='all, delete-orphan'
    )

    # ── Convenience Property ───────────────────────────────────────────────
    @property
    def groups(self):
        """
        Shortcut: user.groups → list of Group objects (not GroupMember objects).
        
        Without this, you'd write:  [m.group for m in user.group_memberships]
        With this, you just write:  user.groups
        """
        return [membership.group for membership in self.group_memberships]

    def __repr__(self):
        return f'<User {self.email}>'


# =============================================================================
# SECTION 4: GROUP MODEL
# =============================================================================

class Group(db.Model):
    """
    A collection of Users who share expenses together.
    
    Examples: "Goa Trip 2026", "Flat 4B Roommates", "Office Lunch Club"
    
    A User can belong to many Groups.
    A Group can have many Users.
    → This is the many-to-many side, connected via GroupMember.
    """
    __tablename__ = 'groups'

    id          = db.Column(db.Integer, primary_key=True)
    name        = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)

    # Who created this group? FK → users.id
    # When this user is deleted, we can't delete the group automatically
    # (other members still use it), so we set nullable=False but NO cascade.
    created_by  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)

    created_at  = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    # ── Relationships ──────────────────────────────────────────────────────

    # The User who created this group
    creator = db.relationship(
    'User',                   # the actual model class name
    back_populates='created_groups',
    foreign_keys=[created_by]
    )

    # All membership rows for this group
    # delete-orphan: deleting a Group removes all its GroupMember rows
    memberships = db.relationship(
        'GroupMember',
        back_populates='group',
        cascade='all, delete-orphan'
    )

    # All expenses logged under this group
    # delete-orphan: deleting a Group removes all its Expenses (and their Splits)
    expenses = db.relationship(
        'Expense',
        back_populates='group',
        cascade='all, delete-orphan'
    )
    invites = db.relationship(
        'GroupInvite',
        back_populates='group',
        cascade='all, delete-orphan'
    )

    # ── Convenience Property ───────────────────────────────────────────────
    @property
    def members(self):
        """
        Shortcut: group.members → list of User objects.
        Same pattern as user.groups above.
        """
        return [membership.user for membership in self.memberships]

    def __repr__(self):
        return f'<Group "{self.name}" id={self.id}>'


# =============================================================================
# SECTION 5: EXPENSE MODEL
# =============================================================================

class Expense(db.Model):
    """
    A single bill or payment made by one User on behalf of a Group.
    
    Real-world examples:
      "Priyanshu paid ₹1200 for dinner"  → amount=1200, paid_by=priyanshu.id
      "Rahul paid ₹3600 for hotel"        → amount=3600, paid_by=rahul.id
    
    The actual per-person breakdown is stored in the Split model.
    Expense = the "what was paid" record.
    Split   = the "who owes how much" breakdown.
    """
    __tablename__ = 'expenses'

    id          = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String(300), nullable=False)

    # db.Numeric(precision, scale) — stores EXACT decimal values.
    # precision=10 → up to 10 total digits  (e.g. ₹99,999,999.99)
    # scale=2      → 2 digits after decimal  (paise precision)
    # NEVER use Float for money — binary fractions cause rounding errors.
    amount      = db.Column(db.Numeric(10, 2), nullable=False)

    # Who physically paid for this expense (they will be "owed" by others)
    paid_by     = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)

    # Which group this expense belongs to
    group_id    = db.Column(db.Integer, db.ForeignKey('groups.id'), nullable=False)

    # How should this expense be split? (equal / unequal / percentage)
    # We'll use EQUAL for Steps 3 & 4, then unlock the rest in Step 5.
    split_type  = db.Column(
        db.Enum(SplitType),
        default=SplitType.EQUAL,
        nullable=False
    )

    # Optional free-text notes: "for the Airbnb deposit", "includes tip"
    notes       = db.Column(db.Text, nullable=True)

    created_at  = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    # ── Relationships ──────────────────────────────────────────────────────

    # The User who paid — e.g. expense.payer.name → "Priyanshu"
    payer = db.relationship(
        'User',
        back_populates='paid_expenses',
        foreign_keys=[paid_by]
    )

    # The Group this expense belongs to — e.g. expense.group.name → "Goa Trip"
    group = db.relationship(
        'Group',
        back_populates='expenses'
    )

    # All per-person splits for this expense
    # delete-orphan: deleting an Expense also deletes its Split rows
    splits = db.relationship(
        'Split',
        back_populates='expense',
        cascade='all, delete-orphan'
    )
    payers = db.relationship(
        'ExpensePayer',
        back_populates='expense',
        cascade='all, delete-orphan'
    )

    def __repr__(self):
        return f'<Expense "{self.description}" ₹{self.amount}>'
    
# =============================================================================
# SECTION 7: EXPENSEPAYER MODEL (for multi-payer expenses in Step 5)
# =============================================================================

class ExpensePayer(db.Model):
    """
    Represents one person who contributed money to pay an Expense.

    For multi-payer expenses (e.g., Priyanshu + Rahul both paid some part),
    we store one ExpensePayer row per payer with the amount they paid.

    For old single-payer expenses, there will be exactly one row matching
    Expense.paid_by with amount == Expense.amount.
    """
    __tablename__ = 'expense_payers'

    id         = db.Column(db.Integer, primary_key=True)
    expense_id = db.Column(db.Integer, db.ForeignKey('expenses.id'), nullable=False)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'),    nullable=False)

    # How much this user actually paid for this expense
    amount_paid = db.Column(db.Numeric(10, 2), nullable=False)

    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    # Relationships
    expense = db.relationship('Expense', back_populates='payers')
    user    = db.relationship('User')

    def __repr__(self):
        return f'<ExpensePayer expense={self.expense_id} user={self.user_id} paid=₹{self.amount_paid}>'



# =============================================================================
# SECTION 6: SPLIT MODEL
# =============================================================================

class Split(db.Model):
    """
    Represents one person's share of a single Expense.
    
    For every Expense, we create N Split rows — one per group member.
    
    Example: "Hotel ₹3000" split equally among 3 people →
      Split(expense_id=1, user_id=1, amount_owed=1000)  ← Priyanshu
      Split(expense_id=1, user_id=2, amount_owed=1000)  ← Rahul
      Split(expense_id=1, user_id=3, amount_owed=1000)  ← Ankit
    
    If Rahul PAID, his own Split row still exists (amount_owed=1000),
    but we treat it as "settled by default" since he already paid.
    In Step 4 (Dashboard), the balance calculation logic handles this:
      Rahul is owed: 3000 - 1000 = ₹2000 (from the other two)
    
    is_settled tracks whether a specific person has paid their share back.
    settled_at records WHEN they settled — useful for the activity feed in Step 5.
    """
    __tablename__ = 'splits'

    id          = db.Column(db.Integer, primary_key=True)

    # Which expense does this split belong to?
    expense_id  = db.Column(db.Integer, db.ForeignKey('expenses.id'), nullable=False)

    # Which user owes this amount?
    user_id     = db.Column(db.Integer, db.ForeignKey('users.id'),    nullable=False)

    # Exact amount this user owes for this expense
    amount_owed = db.Column(db.Numeric(10, 2), nullable=False)

    # Has this person paid back their share?
    # False by default — settlements are recorded in Step 4.
    is_settled  = db.Column(db.Boolean, default=False, nullable=False)

    # Set automatically when is_settled flips to True (handled in route logic)
    settled_at  = db.Column(db.DateTime, nullable=True)

    # ── Relationships ──────────────────────────────────────────────────────

    # The Expense this split belongs to — e.g. split.expense.description
    expense = db.relationship(
        'Expense',
        back_populates='splits'
    )

    # The User who owes this amount — e.g. split.user.name
    user = db.relationship(
        'User',
        back_populates='splits',
        foreign_keys=[user_id]
    )

    def __repr__(self):
        status = "✓ settled" if self.is_settled else "⏳ pending"
        return f'<Split user={self.user_id} owes=₹{self.amount_owed} [{status}]>'
