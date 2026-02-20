# =============================================================================
# app.py — FairShare Core Application (Final: Step 5)
# =============================================================================

import os
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_DOWN
from functools import wraps
from collections import defaultdict

from flask import (
    Flask, redirect, url_for, session,
    render_template, request, flash
)
from authlib.integrations.flask_client import OAuth
from dotenv import load_dotenv

from extensions import db

load_dotenv()


# =============================================================================
# SECTION 1: APP & SESSION CONFIGURATION
# =============================================================================

app = Flask(__name__)

app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("SECRET_KEY is not set. Add it to your .env file!")

app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)


# =============================================================================
# SECTION 2: DATABASE CONFIGURATION
# =============================================================================

app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get(
    'DATABASE_URL',
    'sqlite:///fairshare.db'
)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)


# =============================================================================
# SECTION 3: GOOGLE OAUTH SETUP
# =============================================================================

oauth = OAuth(app)

GOOGLE_DISCOVERY_URL = 'https://accounts.google.com/.well-known/openid-configuration'

google = oauth.register(
    name='google',
    client_id=os.environ.get('GOOGLE_CLIENT_ID'),
    client_secret=os.environ.get('GOOGLE_CLIENT_SECRET'),
    server_metadata_url=GOOGLE_DISCOVERY_URL,
    client_kwargs={'scope': 'openid email profile'}
)


# =============================================================================
# SECTION 4: MODEL IMPORTS
# =============================================================================
# Imported AFTER db.init_app(app) to avoid circular import.
# models.py imports db from extensions.py — no cycle.

from models import User, Group, GroupMember, Expense, Split, SplitType  # noqa: E402


# =============================================================================
# SECTION 5: HELPER — LOGIN REQUIRED DECORATOR
# =============================================================================

def login_required(f):
    """
    Route decorator that blocks unauthenticated users.
    @wraps(f) preserves the original function name so Flask
    doesn't complain about duplicate endpoint names.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
            flash('Please log in to access that page.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


# =============================================================================
# SECTION 6: HELPER — SPLIT ALGORITHMS
# =============================================================================

def split_equally(total_amount, members, payer_id):
    """
    Divides total equally among members with correct penny rounding.
    Each share is rounded DOWN; the leftover remainder goes to the payer.

    Example: ₹100 / 3 → ₹33.33 + ₹33.33 + ₹33.34 = ₹100.00 ✅

    Returns: {user_id: Decimal(amount_owed)}
    """
    n          = len(members)
    total      = Decimal(str(total_amount))
    per_person = (total / n).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    remainder  = total - (per_person * n)

    result = {member.id: per_person for member in members}

    if payer_id in result:
        result[payer_id] += remainder
    else:
        result[members[0].id] += remainder

    return result


def split_unequally(custom_amounts):
    """
    Passthrough for manually specified per-person amounts.
    Route validates that amounts sum to total before calling this.

    Args:    {user_id: Decimal(amount)}
    Returns: same dict unchanged
    """
    return custom_amounts


def split_by_percentage(total_amount, percentages, payer_id):
    """
    Calculates shares based on percentage of total.
    All shares except the last are rounded DOWN.
    The last person gets the exact remainder — guarantees sum == total.

    Example: ₹100 at 33%/33%/34% → ₹33.00 + ₹33.00 + ₹34.00 = ₹100.00 ✅

    Args:
        total_amount (Decimal): Full bill
        percentages  (dict):    {user_id: Decimal(pct)} — must sum to 100
        payer_id     (int):     Unused here but kept for consistent interface
    Returns: {user_id: Decimal(amount_owed)}
    """
    total         = Decimal(str(total_amount))
    result        = {}
    running_total = Decimal('0')
    items         = list(percentages.items())

    for user_id, pct in items[:-1]:
        share = (total * pct / Decimal('100')).quantize(
            Decimal('0.01'), rounding=ROUND_DOWN
        )
        result[user_id] = share
        running_total  += share

    # Last person gets exact remainder — no rounding error
    last_uid         = items[-1][0]
    result[last_uid] = total - running_total

    return result


# =============================================================================
# SECTION 7: HELPER — BALANCE CALCULATION ENGINE
# =============================================================================

def calculate_balances(current_user_id):
    """
    Scans ALL unsettled splits across ALL groups the current user belongs to
    and returns two aggregated balance views.

    Logic per split row:
      Case A: I paid the expense → the split's user OWES ME → balances[uid] += amt
      Case B: Someone else paid, and it's MY split → I OWE them → balances[uid] -= amt

    Net consolidation across multiple expenses:
      If Rahul owes me ₹100 from one expense but I owe Rahul ₹60 from another:
      → net = +₹40  (Rahul still owes me ₹40)

    Returns:
        owed_to_me  (dict): {User: Decimal} — people who owe you
        i_owe       (dict): {User: Decimal} — people you owe
        net_balance (Decimal): positive = you're owed, negative = you owe
    """
    balances = defaultdict(Decimal)
    user_map = {}

    memberships = GroupMember.query.filter_by(user_id=current_user_id).all()

    for membership in memberships:
        group = membership.group

        for expense in group.expenses:
            # Multi-payer aware logic:
            # Each payer is owed in proportion to how much they paid.
            payer_rows = expense.payers

            # Fallback for old data with no ExpensePayer rows:
            if not payer_rows:
                payer_rows = [type('TmpPayer', (), {
                    'user_id': expense.paid_by,
                    'amount_paid': expense.amount
                })()]

            total_paid = sum(
                Decimal(str(p.amount_paid)) for p in payer_rows
            ) or Decimal('1')  # avoid div-by-zero

            for split in expense.splits:

                if split.is_settled:
                    continue

                # This user’s own share; we don’t consider “owing yourself”
                # directly in per-split logic — repayments are between
                # debtors and the actual payers.
                if split.user_id == expense.paid_by and len(payer_rows) == 1:
                    continue

                amt_owed = Decimal(str(split.amount_owed))

                # For each payer, compute how much of this split they “fronted”
                for p in payer_rows:
                    payer_id = p.user_id
                    payer_paid = Decimal(str(p.amount_paid))

                    # Proportional share of this split that this payer covered
                    payer_share_of_split = (payer_paid / total_paid) * amt_owed

                    if payer_id == split.user_id:
                        # A person who paid also owes themselves their share.
                        # That self-part is effectively already settled, so skip.
                        continue

                    if payer_id == current_user_id and split.user_id != current_user_id:
                        # I am the payer for this portion; other person owes me
                        other_id = split.user_id
                        balances[other_id] += payer_share_of_split
                        if other_id not in user_map:
                            user_map[other_id] = split.user

                    elif split.user_id == current_user_id and payer_id != current_user_id:
                        # I am the debtor for this portion; I owe that payer
                        other_id = payer_id
                        balances[other_id] -= payer_share_of_split
                        if other_id not in user_map:
                            # find User object for payer
                            user_map[other_id] = p.user if hasattr(p, 'user') else expense.payer

    owed_to_me = {}
    i_owe      = {}

    for uid, net_amount in balances.items():
        if uid not in user_map:
            continue
        user_obj = user_map[uid]
        if net_amount > Decimal('0'):
            owed_to_me[user_obj] = net_amount
        elif net_amount < Decimal('0'):
            i_owe[user_obj] = abs(net_amount)

    total_owed_to_me = sum(owed_to_me.values(), Decimal('0'))
    total_i_owe      = sum(i_owe.values(),      Decimal('0'))
    net_balance      = total_owed_to_me - total_i_owe

    return owed_to_me, i_owe, net_balance


# =============================================================================
# SECTION 8: HELPER — DEBT SIMPLIFICATION ALGORITHM
# =============================================================================

def simplify_debts(group_id):
    """
    Greedy net-balance algorithm that minimizes the number of transactions
    needed to settle all debts within a group.

    ALGORITHM:
    1. Compute net balance per person across all unsettled splits.
         positive net → creditor (is owed money)
         negative net → debtor   (owes money)
    2. Sort creditors DESC, debtors DESC by absolute amount.
    3. Greedily match largest creditor ↔ largest debtor.
         Settle min(credit, debit) in one transaction.
         Reduce both by that amount. Advance pointer when one hits zero.
    4. Repeat until all balances are zero.

    Worst case: N-1 transactions vs N*(N-1)/2 naive — optimal.

    Returns:
        list of tuples: [(debtor User, creditor User, Decimal amount), ...]
        Empty list if everyone is already settled.
    """
    group        = db.get_or_404(Group, group_id)
    net_balances = defaultdict(Decimal)
    user_map     = {}

    for expense in group.expenses:
        for split in expense.splits:
            if split.is_settled:
                continue
            if split.user_id == expense.paid_by:
                continue

            amt = Decimal(str(split.amount_owed))
            net_balances[expense.paid_by] += amt   # payer is owed
            net_balances[split.user_id]   -= amt   # debtor owes

            if expense.paid_by not in user_map:
                user_map[expense.paid_by] = expense.payer
            if split.user_id not in user_map:
                user_map[split.user_id] = split.user

    # Separate into creditors (positive) and debtors (negative)
    # Use mutable lists [amount, user_id] for in-place reduction
    creditors = sorted(
        [[amt, uid] for uid, amt in net_balances.items() if amt > 0],
        key=lambda x: x[0], reverse=True
    )
    debtors = sorted(
        [[abs(amt), uid] for uid, amt in net_balances.items() if amt < 0],
        key=lambda x: x[0], reverse=True
    )

    transactions = []
    i = j = 0

    while i < len(creditors) and j < len(debtors):
        credit_amt, creditor_id = creditors[i]
        debit_amt,  debtor_id   = debtors[j]

        settled = min(credit_amt, debit_amt).quantize(Decimal('0.01'))

        if settled > Decimal('0'):
            transactions.append((
                user_map.get(debtor_id),
                user_map.get(creditor_id),
                settled
            ))

        creditors[i][0] -= settled
        debtors[j][0]   -= settled

        # Small epsilon accounts for floating point residue
        if creditors[i][0] <= Decimal('0.001'):
            i += 1
        if debtors[j][0] <= Decimal('0.001'):
            j += 1

    return transactions


# =============================================================================
# SECTION 9: AUTH ROUTES
# =============================================================================

@app.route('/')
def index():
    """
    Landing page for guests.
    Logged-in users are immediately redirected to /dashboard.
    """
    if 'user' in session:
        return redirect(url_for('dashboard'))
    return render_template('index.html')


@app.route('/login')
def login():
    redirect_uri = url_for('callback', _external=True)
    return oauth.google.authorize_redirect(redirect_uri)


@app.route('/callback')
def callback():
    token    = oauth.google.authorize_access_token()
    userinfo = token['userinfo']

    user = User.query.filter_by(google_id=userinfo['sub']).first()

    if user is None:
        user = User(
            google_id=userinfo['sub'],
            name=userinfo['name'],
            email=userinfo['email'],
            avatar=userinfo.get('picture')
        )
        db.session.add(user)
        db.session.commit()
        print(f"[AUTH] ✅ New user registered: {user.email}")
    else:
        user.name   = userinfo['name']
        user.avatar = userinfo.get('picture')
        db.session.commit()
        print(f"[AUTH] 👋 Returning user: {user.email}")

    session.permanent = True
    session['user'] = {
        'id':     user.id,
        'name':   user.name,
        'email':  user.email,
        'avatar': user.avatar
    }

    return redirect(url_for('dashboard'))


@app.route('/logout')
def logout():
    user_email = session.get('user', {}).get('email', 'unknown')
    session.clear()
    print(f"[AUTH] 👋 User logged out: {user_email}")
    return redirect(url_for('index'))


# =============================================================================
# SECTION 10: DASHBOARD ROUTE
# =============================================================================

@app.route('/dashboard')
@login_required
def dashboard():
    """
    Main screen. Shows:
      1. Net balance card (green = owed, red = you owe)
      2. People who owe you
      3. People you owe
      4. All groups with unsettled expense counts
    """
    current_user_id = session['user']['id']

    owed_to_me, i_owe, net_balance = calculate_balances(current_user_id)

    memberships = GroupMember.query.filter_by(user_id=current_user_id).all()
    groups      = [m.group for m in memberships]

    # Per-group unsettled expense count for badge display
    group_summaries = {}
    for group in groups:
        unsettled_count = 0
        for expense in group.expenses:
            for split in expense.splits:
                if split.user_id == current_user_id and not split.is_settled:
                    unsettled_count += 1
                    break
        group_summaries[group.id] = unsettled_count

    return render_template(
        'dashboard.html',
        user            = session['user'],
        owed_to_me      = owed_to_me,
        i_owe           = i_owe,
        net_balance     = net_balance,
        groups          = groups,
        group_summaries = group_summaries
    )


# =============================================================================
# SECTION 11: GROUP ROUTES
# =============================================================================

@app.route('/group/create', methods=['GET', 'POST'])
@login_required
def create_group():
    """
    GET  → Render create group form.
    POST → Create group, add creator as admin, add invited members by email.
    """
    if request.method == 'POST':
        name            = request.form.get('name', '').strip()
        description     = request.form.get('description', '').strip()
        emails_raw      = request.form.get('member_emails', '')
        current_user_id = session['user']['id']

        if not name:
            flash('Group name is required.', 'error')
            return render_template('create_group.html', user=session['user'])

        group = Group(
            name        = name,
            description = description or None,
            created_by  = current_user_id
        )
        db.session.add(group)
        db.session.flush()  # Get group.id before creating memberships

        db.session.add(GroupMember(
            user_id  = current_user_id,
            group_id = group.id,
            role     = 'admin'
        ))

        not_found_emails = []
        email_list       = [e.strip().lower() for e in emails_raw.splitlines() if e.strip()]

        for email in email_list:
            if email == session['user']['email'].lower():
                continue
            invited_user = User.query.filter_by(email=email).first()
            if invited_user:
                db.session.add(GroupMember(
                    user_id  = invited_user.id,
                    group_id = group.id,
                    role     = 'member'
                ))
            else:
                not_found_emails.append(email)

        db.session.commit()

        if not_found_emails:
            flash(
                f"Group created! These emails weren't found: "
                f"{', '.join(not_found_emails)}",
                'warning'
            )
        else:
            flash(f'Group "{name}" created successfully!', 'success')

        return redirect(url_for('view_group', group_id=group.id))

    return render_template('create_group.html', user=session['user'])


@app.route('/group/<int:group_id>')
@login_required
def view_group(group_id):
    """
    Displays group page with member list and expense feed.
    Enforces membership — non-members are redirected.
    """
    group           = db.get_or_404(Group, group_id)
    current_user_id = session['user']['id']

    membership = GroupMember.query.filter_by(
        user_id=current_user_id, group_id=group_id
    ).first()

    if not membership:
        flash("You are not a member of that group.", 'error')
        return redirect(url_for('dashboard'))

    expenses = Expense.query.filter_by(group_id=group_id)\
                            .order_by(Expense.created_at.desc()).all()

    return render_template(
        'group.html',
        user     = session['user'],
        group    = group,
        expenses = expenses
    )


# =============================================================================
# SECTION 12: EXPENSE ROUTES
# =============================================================================

@app.route('/group/<int:group_id>/expense/add', methods=['GET', 'POST'])
@login_required
def add_expense(group_id):
    """
    GET  → Render the add expense form (supports 3 split modes).
    POST → Validate, create Expense row, run the appropriate split
           algorithm, write one Split row per person, commit atomically.

    Split modes:
        equal      → split_equally()       — divide by N, remainder to payer
        unequal    → split_unequally()     — manual amounts, must sum to total
        percentage → split_by_percentage() — % shares, must sum to 100
    """
    group           = db.get_or_404(Group, group_id)
    current_user_id = session['user']['id']

    membership = GroupMember.query.filter_by(
        user_id=current_user_id, group_id=group_id
    ).first()

    if not membership:
        flash("You are not a member of that group.", 'error')
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        split_type_str = request.form.get('split_type', 'equal')
        description    = request.form.get('description', '').strip()
        amount_str     = request.form.get('amount', '').strip()
        paid_by_id     = request.form.get('paid_by', type=int)

        # --- Validate common fields ---
        errors = []
        if not description:
            errors.append('Description is required.')

        amount = None
        if not amount_str:
            errors.append('Amount is required.')
        else:
            try:
                amount = Decimal(amount_str)
                if amount <= 0:
                    errors.append('Amount must be greater than zero.')
            except Exception:
                errors.append('Amount must be a valid number (e.g. 1200.50).')

        if not paid_by_id:
            errors.append('Please select who paid.')

        # Map form string → SplitType enum
        split_type_map = {
            'equal':      SplitType.EQUAL,
            'unequal':    SplitType.UNEQUAL,
            'percentage': SplitType.PERCENTAGE,
        }
        split_type    = split_type_map.get(split_type_str, SplitType.EQUAL)
        split_amounts = {}                  # {user_id: Decimal} — filled below
        all_member_ids = [m.id for m in group.members]
        # --- Multi-payer parsing (optional) ---
        # Form fields: paid_<user_id> for each member.
        # If all are blank/zero → fall back to single payer (paid_by_id pays full).
        payer_shares = {}
        if amount and not errors:
            total_paid_entered = Decimal('0')
            for mid in all_member_ids:
                val = request.form.get(f'paid_{mid}', '').strip()
                if val:
                    try:
                        paid_amt = Decimal(val)
                    except Exception:
                        errors.append('Invalid amount in "Who Paid" section.')
                        break
                    if paid_amt < 0:
                        errors.append('Paid amounts cannot be negative.')
                        break
                    if paid_amt > 0:
                        payer_shares[mid] = paid_amt
                        total_paid_entered += paid_amt

            # If any error in parsing, we'll bail out below
            if not errors:
                if total_paid_entered == 0:
                    # No multi-payer data → primary payer pays full amount
                    payer_shares = {paid_by_id: amount}
                elif abs(total_paid_entered - amount) > Decimal('0.01'):
                    errors.append(
                        f'Paid amounts sum to ₹{total_paid_entered:.2f} '
                        f'but total is ₹{amount:.2f}. They must match.'
                    )

        # --- Validate + compute split amounts per mode ---
        if not errors:
            if split_type == SplitType.EQUAL:
                selected_ids = request.form.getlist('members', type=int)
                if len(selected_ids) < 2:
                    errors.append('Select at least 2 members for equal split.')
                else:
                    selected_members = User.query.filter(User.id.in_(selected_ids)).all()
                    split_amounts    = split_equally(amount, selected_members, paid_by_id)

            elif split_type == SplitType.UNEQUAL:
                custom = {}
                for mid in all_member_ids:
                    val = request.form.get(f'amount_{mid}', '').strip()
                    if val:
                        try:
                            custom[mid] = Decimal(val)
                        except Exception:
                            errors.append('Invalid amount for one of the members.')
                            break

                if not errors:
                    total_custom = sum(custom.values(), Decimal('0'))
                    if abs(total_custom - amount) > Decimal('0.01'):
                        errors.append(
                            f'Custom amounts sum to ₹{total_custom:.2f} '
                            f'but total is ₹{amount:.2f}. They must match.'
                        )
                    elif len(custom) < 2:
                        errors.append('Enter amounts for at least 2 members.')
                    else:
                        split_amounts = split_unequally(custom)

            elif split_type == SplitType.PERCENTAGE:
                pcts = {}
                for mid in all_member_ids:
                    val = request.form.get(f'pct_{mid}', '').strip()
                    if val:
                        try:
                            pcts[mid] = Decimal(val)
                        except Exception:
                            errors.append('Invalid percentage for one of the members.')
                            break

                if not errors:
                    total_pct = sum(pcts.values(), Decimal('0'))
                    if abs(total_pct - Decimal('100')) > Decimal('0.01'):
                        errors.append(
                            f'Percentages sum to {total_pct:.1f}% — must equal 100%.'
                        )
                    elif len(pcts) < 2:
                        errors.append('Enter percentages for at least 2 members.')
                    else:
                        split_amounts = split_by_percentage(amount, pcts, paid_by_id)

        # --- Bail out on any error ---
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('add_expense.html', user=session['user'], group=group)

         # --- Write Expense + Splits + Payers atomically ---
        expense = Expense(
            description = description,
            amount      = amount,
            paid_by     = paid_by_id,   # primary payer (for UI)
            group_id    = group_id,
            split_type  = split_type
        )
        db.session.add(expense)
        db.session.flush()  # Get expense.id

        # Create ExpensePayer rows for actual contributions
        for uid, paid_amt in payer_shares.items():
            db.session.add(ExpensePayer(
                expense_id  = expense.id,
                user_id     = uid,
                amount_paid = paid_amt
            ))

        # Create Split rows
        for uid, amt_owed in split_amounts.items():
            # If user is one of the payers and paid at least their share,
            # we can consider their split settled; otherwise unsettled.
            paid_amt = payer_shares.get(uid, Decimal('0'))
            is_settled = paid_amt >= amt_owed
            db.session.add(Split(
                expense_id  = expense.id,
                user_id     = uid,
                amount_owed = amt_owed,
                is_settled  = is_settled,
                settled_at  = datetime.now(timezone.utc) if is_settled else None
            ))

        db.session.commit()


        flash(
            f'Expense "{description}" of ₹{amount:.2f} added '
            f'({split_type_str} split)!',
            'success'
        )
        return redirect(url_for('view_group', group_id=group_id))

    return render_template('add_expense.html', user=session['user'], group=group)


@app.route('/group/<int:group_id>/expense/<int:expense_id>/settle', methods=['POST'])
@login_required
def settle_expense(group_id, expense_id):
    """
    Marks the current user's Split for a given expense as settled.
    POST-only. Users can only settle their OWN split row.
    """
    current_user_id = session['user']['id']

    split = Split.query.filter_by(
        expense_id=expense_id,
        user_id=current_user_id
    ).first()

    if not split:
        flash('No split found for you on that expense.', 'error')
        return redirect(url_for('view_group', group_id=group_id))

    if split.is_settled:
        flash('That expense is already settled.', 'info')
        return redirect(url_for('view_group', group_id=group_id))

    split.is_settled = True
    split.settled_at = datetime.now(timezone.utc)
    db.session.commit()

    flash('Payment marked as settled! ✅', 'success')
    return redirect(url_for('view_group', group_id=group_id))


@app.route('/group/<int:group_id>/simplify')
@login_required
def simplify_group(group_id):
    """
    Runs the debt simplification algorithm and displays the minimum
    set of transactions to settle all debts in the group.
    Read-only — does not write anything to the DB.
    """
    group           = db.get_or_404(Group, group_id)
    current_user_id = session['user']['id']

    membership = GroupMember.query.filter_by(
        user_id=current_user_id, group_id=group_id
    ).first()

    if not membership:
        flash("You are not a member of that group.", 'error')
        return redirect(url_for('dashboard'))

    transactions = simplify_debts(group_id)

    return render_template(
        'simplify.html',
        user         = session['user'],
        group        = group,
        transactions = transactions
    )


# =============================================================================
# SECTION 13: ACTIVITY FEED ROUTE
# =============================================================================

@app.route('/activity')
@login_required
def activity():
    """
    Unified activity feed — 50 most recent expense + settlement events
    across ALL groups the current user belongs to, sorted newest first.

    Merges two event types:
        'expense'    — a new expense was added to any of your groups
        'settlement' — you personally settled a split
    """
    current_user_id = session['user']['id']

    memberships = GroupMember.query.filter_by(user_id=current_user_id).all()
    group_ids   = [m.group_id for m in memberships]

    if not group_ids:
        return render_template('activity.html', user=session['user'], events=[])

    # Recent expenses across all groups
    recent_expenses = (
        Expense.query
        .filter(Expense.group_id.in_(group_ids))
        .order_by(Expense.created_at.desc())
        .limit(40)
        .all()
    )

    # Recent settlements made BY the current user
    recent_settlements = (
        Split.query
        .filter(
            Split.is_settled == True,
            Split.settled_at != None,
            Split.user_id == current_user_id
        )
        .order_by(Split.settled_at.desc())
        .limit(20)
        .all()
    )

    # Build unified event list
    events = []

    for expense in recent_expenses:
        events.append({
            'type':      'expense',
            'timestamp': expense.created_at,
            'expense':   expense,
            'group':     expense.group,
        })

    for split in recent_settlements:
        # Skip payer's own pre-settled split — not a real settlement event
        if split.user_id == split.expense.paid_by:
            continue
        events.append({
            'type':      'settlement',
            'timestamp': split.settled_at,
            'split':     split,
            'expense':   split.expense,
            'group':     split.expense.group,
        })

    # Sort newest first, cap at 50
    events.sort(key=lambda e: e['timestamp'], reverse=True)

    return render_template(
        'activity.html',
        user   = session['user'],
        events = events[:50]
    )


# =============================================================================
# SECTION 14: APPLICATION ENTRY POINT
# =============================================================================

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        print("[DB] ✅ Tables verified/created:")
        print("       → users, groups, group_members, expenses, splits")

    app.run(debug=True, port=5000)
