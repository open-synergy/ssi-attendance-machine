# Copyright 2024 OpenSynergy Indonesia
# Copyright 2024 PT. Simetri Sinergi Indonesia
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import json
import logging
from datetime import datetime

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.osv import expression
from odoo.tools import config

_logger = logging.getLogger(__name__)


class AttendanceMachineImportData(models.Model):
    """
    One line per row in the attendance file. Stores the raw JSON row data
    and tracks the resulting hr.timesheet_attendance record created from it.
    """

    _name = "attendance_machine_import.data"
    _description = "Attendance Machine Import - Data"
    _order = "import_id, sequence"

    import_id = fields.Many2one(
        string="# Import",
        comodel_name="attendance_machine_import",
        required=True,
        ondelete="cascade",
        help="The import document this line belongs to.",
    )
    sequence = fields.Integer(
        string="Sequence",
        required=True,
        default=5,
        help="Row sequence from the source file.",
    )
    data = fields.Text(
        string="Data",
        help="Raw row data from the attendance file, stored as a JSON object.",
    )
    attendance_id = fields.Many2one(
        string="Attendance",
        comodel_name="hr.timesheet_attendance",
        ondelete="set null",
        help="The timesheet attendance record created from this data line.",
    )
    attendance_link_type = fields.Selection(
        string="Attendance Link Type",
        selection=[
            ("created", "Created"),
            ("closed", "Closed"),
            ("linked", "Linked"),
        ],
        readonly=True,
        copy=False,
        help="How this data line obtained its attendance. Created: this line "
        "created the record. Closed: this line wrote the check-out of an "
        "existing record. Linked: this line only points to an existing "
        "record. Cancelling the import reverts only what this line did.",
    )
    attendance_check_out_written = fields.Datetime(
        string="Written Check-out",
        readonly=True,
        copy=False,
        help="Check-out value this data line wrote on an attendance that it "
        "did not create. On cancellation the check-out is cleared only "
        "while it still equals this value.",
    )
    employee_id = fields.Many2one(
        string="Employee",
        comodel_name="hr.employee",
        related="attendance_id.sheet_id.employee_id",
        store=True,
        help="Employee derived from the linked attendance record's timesheet.",
    )
    state = fields.Selection(
        string="Status",
        selection=[
            ("draft", "Draft"),
            ("done", "Done"),
            ("error", "Error"),
            ("ignored", "Ignored"),
        ],
        default="draft",
        required=True,
        readonly=True,
        copy=False,
        help="Processing status of this data line.",
    )
    error_message = fields.Text(
        string="Error Message",
        readonly=True,
        copy=False,
        help="Reason why this data line failed to be converted into an "
        "attendance record.",
    )
    ignore_reason = fields.Text(
        string="Ignore Reason",
        copy=False,
        help="Reason why this data line is excluded from the import.",
    )
    queue_job_id = fields.Many2one(
        string="Queue Job",
        comodel_name="queue.job",
        readonly=True,
        ondelete="set null",
        copy=False,
        help="Queue job that processes this data line.",
    )

    def name_get(self):
        """Display a line as its import document and row sequence.

        :return: list of ``(id, display_name)`` tuples, one per record,
            formatted ``<import document name or '/'> #<sequence>``
        """
        result = []
        for record in self:
            name = "%s #%s" % (record.import_id.name or "/", record.sequence)
            result.append((record.id, name))
        return result

    @api.model
    def _name_search(
        self,
        name,
        args=None,
        operator="ilike",
        limit=100,
        name_get_uid=None,
    ):
        """Search lines by import document name or employee name.

        :param name: text typed by the user
        :param args: extra search domain
        :param operator: comparison operator applied to ``name``
        :param limit: maximum number of records returned
        :param name_get_uid: user used to check access rights
        :return: ids of the matching records
        """
        if not name or operator in expression.NEGATIVE_TERM_OPERATORS:
            return super()._name_search(
                name,
                args=args,
                operator=operator,
                limit=limit,
                name_get_uid=name_get_uid,
            )
        domain = [
            "|",
            ("import_id.name", operator, name),
            ("employee_id.name", operator, name),
        ]
        return self._search(
            expression.AND([domain, args or []]),
            limit=limit,
            access_rights_uid=name_get_uid,
        )

    # -------------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------------

    def _get_row_data(self):
        """Decode ``data`` (raw JSON row) into a plain dict.

        :return: dict of column name/index to cell value; empty dict
            when ``data`` is empty or not valid JSON
        """
        self.ensure_one()
        if not self.data:
            return {}
        try:
            return json.loads(self.data)
        except (ValueError, TypeError):
            return {}

    def _get_mapping(self):
        """Return the CSV mapping configured on this line's machine.

        :return: ``attendance_machine_csv_mapping`` record, possibly
            empty
        """
        self.ensure_one()
        return self.import_id.machine_id.csv_mapping_id

    def _find_employee(self, employee_code):
        """Return the hr.employee record matching the given machine employee code."""
        self.ensure_one()
        machine = self.import_id.machine_id
        emp_line = machine.employee_ids.filtered(
            lambda e: not e.ignore_code
            and (e.employee_code or "").strip() == (employee_code or "").strip()
        )
        if emp_line:
            return emp_line[0].employee_id
        return self.env["hr.employee"]

    def _find_sheet(self, employee, date):
        """Return the open hr.timesheet covering employee on date, or empty recordset."""
        return self.env["hr.timesheet"].search(
            [
                ("employee_id", "=", employee.id),
                ("date_start", "<=", date),
                ("date_end", ">=", date),
                ("state", "=", "open"),
            ],
            limit=1,
        )

    def _find_open_attendance(self, employee, att_date, before_dt):
        """Return the most recent still-open attendance to close.

        Used by the ``single`` row mode branch of
        ``_run_process_attendance`` so a check-in-only row can close an
        attendance opened earlier the same day by a *different* import
        row -- including one scanned on a different machine -- instead
        of always spawning a second, never-closed attendance.

        :param employee: ``hr.employee`` the attendance belongs to
        :param att_date: attendance date to match
        :param before_dt: only an attendance whose ``check_in`` is
            strictly earlier than this UTC datetime is considered, so
            a row can never close an attendance opened after it --
            including one it would otherwise close on itself
        :return: ``hr.timesheet_attendance`` recordset with at most
            one record, empty when no open attendance qualifies
        """
        return self.env["hr.timesheet_attendance"].search(
            [
                ("employee_id", "=", employee.id),
                ("date", "=", att_date),
                ("check_out", "=", False),
                ("check_in", "<", before_dt),
            ],
            order="check_in desc",
            limit=1,
        )

    def _create_sign_out_only_attendance(self, employee, att_date, dt_utc):
        """Create (or reuse) a placeholder attendance for a lone sign-out.

        Only called from the ``separate`` row-mode branch of
        ``_run_process_attendance``, and only when the mapping's
        ``allow_sign_out_only`` flag is enabled and no open attendance
        was found to close. Both ``check_in`` and ``check_out`` are
        set to the sign-out scan time -- so ``total_hour`` computes to
        0 and ``_order`` placement is unaffected -- and
        ``reason_check_in_id`` is tagged with the "no sign-in"
        system reason so the placeholder can be found and corrected
        later.

        Idempotent: retrying the same sign-out event (e.g. a second
        import of the same file) must not spawn a second placeholder,
        so an existing attendance with the exact same
        employee/date/check_in/check_out is reused instead of
        creating a new one.

        :param employee: ``hr.employee`` the placeholder belongs to
        :param att_date: attendance date
        :param dt_utc: sign-out scan time (UTC, naive) used for both
            ``check_in`` and ``check_out``
        The line's ``attendance_link_type`` is set here, because only
        this method knows whether the placeholder was created
        (``created``) or reused (``linked``).

        :return: id of the placeholder (or reused) attendance
        :raises UserError: if no open timesheet covers ``att_date``
        """
        self.ensure_one()
        Attendance = self.env["hr.timesheet_attendance"]  # pylint: disable=invalid-name
        existing = Attendance.search(
            [
                ("employee_id", "=", employee.id),
                ("date", "=", att_date),
                ("check_in", "=", dt_utc),
                ("check_out", "=", dt_utc),
            ],
            limit=1,
        )
        if existing:
            self.attendance_link_type = "linked"
            return existing.id
        sheet = self._find_sheet(employee, att_date)
        if not sheet:
            raise UserError(
                _(
                    """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: No open timesheet found for employee '%s' on date %s
Solution: Create or open a timesheet for this employee covering the date,
          then retry the queue job"""
                )
                % (
                    self.import_id.name or str(self.import_id.id),
                    self.sequence,
                    employee.name,
                    att_date,
                )
            )
        vals = self._prepare_attendance_vals(
            employee, sheet, att_date, dt_utc, check_out=dt_utc
        )
        vals["reason_check_in_id"] = self.env.ref(
            "ssi_attendance_machine.hr_attendance_reason_machine_no_sign_in"
        ).id
        att = Attendance.create(vals)
        self.attendance_link_type = "created"
        return att.id

    def _prepare_attendance_vals(
        self, employee, sheet, att_date, check_in, check_out=False
    ):
        """Build the vals dict for the hr.timesheet_attendance record.

        Single hook point so glue modules can inject extra dimensions
        (e.g. operating unit) without touching the core import logic.
        """
        self.ensure_one()
        vals = {
            "employee_id": employee.id,
            "date": att_date,
            "check_in": check_in,
            "sheet_id": sheet.id,
        }
        if check_out:
            vals["check_out"] = check_out
        return vals

    def _parse_datetime(self, value, fmt):
        """Parse a datetime string using the given strptime format string."""
        if not value or not fmt:
            return False
        try:
            return datetime.strptime(value.strip(), fmt.strip())
        except (ValueError, TypeError):
            return False

    def _to_utc(self, naive_dt):
        """Convert a naive datetime (assumed to be in the user's timezone) to UTC."""
        if not naive_dt:
            return False
        tz_name = self.env.user.tz or "UTC"
        try:
            local_tz = pytz.timezone(tz_name)
            local_dt = local_tz.localize(naive_dt, is_dst=None)
            return local_dt.astimezone(pytz.utc).replace(tzinfo=None)
        except Exception:
            return naive_dt

    def _extract_datetime_single(
        self, row, mapping, direction
    ):  # pylint: disable=no-else-return
        """
        Extract a datetime value from a single-row mode row.
        direction: 'in' for check-in, 'out' for check-out.
        """
        if mapping.datetime_mode == "combined":
            col = (
                mapping.check_in_column
                if direction == "in"
                else mapping.check_out_column
            )
            if not col:
                return False
            value = row.get(col, "")
            return self._parse_datetime(value, mapping.datetime_format)
        else:
            if direction == "in":
                date_col = mapping.check_in_date_column
                time_col = mapping.check_in_time_column
            else:
                date_col = mapping.check_out_date_column
                time_col = mapping.check_out_time_column
            if not date_col:
                return False
            date_val = row.get(date_col, "")
            time_val = row.get(time_col or "", "")
            combined = (date_val or "").strip() + " " + (time_val or "").strip()
            fmt = (
                (mapping.date_format or "%Y-%m-%d")
                + " "
                + (mapping.time_format or "%H:%M:%S")
            )
            return self._parse_datetime(combined, fmt)

    def _extract_datetime_separate(
        self, row, mapping
    ):  # pylint: disable=no-else-return
        """
        Extract a datetime value from a separate-rows mode row.
        """
        if mapping.datetime_mode == "combined":
            col = mapping.datetime_column
            if not col:
                return False
            value = row.get(col, "")
            return self._parse_datetime(value, mapping.datetime_format)
        else:
            date_col = mapping.date_column
            time_col = mapping.time_column
            if not date_col:
                return False
            date_val = row.get(date_col, "")
            time_val = row.get(time_col or "", "")
            combined = (date_val or "").strip() + " " + (time_val or "").strip()
            fmt = (
                (mapping.date_format or "%Y-%m-%d")
                + " "
                + (mapping.time_format or "%H:%M:%S")
            )
            return self._parse_datetime(combined, fmt)

    # -------------------------------------------------------------------------
    # Queue job methods
    # -------------------------------------------------------------------------

    def _process_attendance(self):
        """
        Entry point called by the queue job. Runs the actual conversion
        inside a savepoint so that any partially created attendance record is
        rolled back on failure. Failures are recorded on the line as
        state='error' (through ``_record_error_in_new_cursor``, so the
        write survives the job runner's rollback) and then re-raised, so
        the queue job itself ends up 'failed' and its failure is visible
        on the ``queue.job`` record.

        `_run_process_attendance` returns True when it already resolved the
        line itself (currently: excluded rows, written to state='ignored').
        In that case the final unconditional state='done' write below must be
        skipped, otherwise it would overwrite the 'ignored' state.

        :raises Exception: the original exception raised while processing
            the row, after the error has been recorded on the line
        """
        self.ensure_one()
        if self.state in ("done", "ignored"):
            return True
        try:
            with self.env.cr.savepoint():
                already_resolved = self._run_process_attendance()
        except Exception as error:  # pylint: disable=broad-except
            self._record_error_in_new_cursor(str(error))
            raise
        if already_resolved:
            return True
        self.write({"state": "done", "error_message": False})
        return True

    def _record_error_in_new_cursor(self, message):
        """Persist the failure on this line, surviving the job rollback.

        The queue_job runner rolls back the job's own transaction when
        an exception escapes ``_process_attendance``, so a plain
        ``write()`` here would be lost. This opens a fresh cursor from
        the registry, writes ``state='error'`` and ``error_message``,
        commits, then closes it -- independent of the caller's
        transaction. Must be called after the ``with
        self.env.cr.savepoint()`` block has exited, so the row lock
        taken inside the savepoint is already released; otherwise the
        second cursor would deadlock against the first while trying to
        update the same row.

        In test mode a second cursor is a separate connection that
        cannot see the current test transaction's not-yet-committed
        rows, and its commit would leak outside the test's rollback,
        so the write happens on the current cursor instead. Test mode
        is detected as ``self.env.registry.in_test_mode() or
        config['test_enable']``: ``in_test_mode()`` alone only reflects
        ``HttpCase``'s ``TestCursor`` savepoint wrapping and stays
        ``False`` for plain ``TransactionCase`` -- the base class
        ``YamlTransactionCase`` and this module's own Python tests
        actually use -- so it alone would miss most unit tests and
        silently no-op the write against an invisible row.
        ``config['test_enable']`` is the process-wide flag set by the
        test runner (``--test-enable``/``--test-tags``) regardless of
        which test base class is in use, so combining both catches
        every test run while staying ``False`` in production.

        Never raises: any failure while recording the error is logged
        instead, so it does not mask the original exception being
        propagated by the caller.

        :param message: error text to store in ``error_message``
        """
        self.ensure_one()
        try:
            if self.env.registry.in_test_mode() or config["test_enable"]:
                self.write({"state": "error", "error_message": message})
                return
            with self.pool.cursor() as new_cr:
                new_env = api.Environment(new_cr, self.env.uid, self.env.context)
                new_env[self._name].browse(self.id).write(
                    {"state": "error", "error_message": message}
                )
        except Exception:  # pylint: disable=broad-except
            _logger.exception("Failed to record error on %s id %s", self._name, self.id)

    def _check_exclude(self, row, mapping):
        """
        Check whether this row must be discarded before processing, based on
        the mapping's Exclude Column / Exclude Values. When it matches, the
        line is written directly to state='ignored' with an auto-filled
        ignore_reason, and attendance_id/hr.timesheet_attendance are never
        touched. Returns True when the row was excluded, False otherwise.
        """
        self.ensure_one()
        exclude_tokens = mapping._get_exclude_value_tokens()
        if not exclude_tokens:
            return False
        value = str(row.get(mapping.exclude_column, "")).strip()
        if value not in exclude_tokens:
            return False
        self.write(
            {
                "state": "ignored",
                "ignore_reason": _(
                    "Row excluded before processing: column '%s' has value "
                    "'%s', which matches the Exclude Values configured on "
                    "the CSV mapping."
                )
                % (mapping.exclude_column, value),
            }
        )
        return True

    def _check_ignored_code(self, row, mapping):
        """Resolve the line as ignored when its code is flagged on the machine.

        When the stripped employee code matches a machine employee row
        flagged ``ignore_code``, the line is written directly to
        ``state='ignored'`` with an auto-filled ``ignore_reason`` and
        no attendance is touched.

        :param row: parsed row data of this line
        :param mapping: CSV mapping of the line's machine
        :return: ``True`` when the line was ignored, ``False`` otherwise
        """
        self.ensure_one()
        code = str(row.get(mapping.employee_column or "", "")).strip()
        if not code:
            return False
        ignored = self.import_id.machine_id.employee_ids.filtered(
            lambda e: e.ignore_code and (e.employee_code or "").strip() == code
        )
        if not ignored:
            return False
        self.write(
            {
                "state": "ignored",
                "ignore_reason": _("Employee code '%s' is ignored on this machine: %s")
                % (code, ignored[0].ignore_reason),
            }
        )
        return True

    def _run_process_attendance(  # noqa: C901
        self,
    ):  # pylint: disable=R0914,R0912,R0915,W8120
        """Parse the row and create/update its ``hr.timesheet_attendance``.

        Reads the raw JSON row data and applies the machine's CSV
        mapping to build (or update) the linked attendance record.
        Idempotent: if ``attendance_id`` is already set, does nothing,
        so a retry never creates a duplicate.

        Also records on ``attendance_link_type`` what this line did to
        the attendance, and on ``attendance_check_out_written`` the
        check-out it wrote on an attendance it did not create, so that
        ``_cancel_attendance`` can revert exactly that.

        :return: ``True`` when the line already resolved itself
            (currently: excluded rows and ignored employee codes, written to
            ``state='ignored'``),
            meaning the caller must not overwrite it with
            ``state='done'``; a falsy value for the normal
            create/update-attendance path
        """
        self.ensure_one()
        if self.attendance_id:
            return False
        mapping = self._get_mapping()
        if not mapping:
            raise UserError(
                _(
                    """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: No CSV mapping is configured on the attendance machine
Solution: Configure a CSV mapping on the attendance machine, then retry the queue job"""
                )
                % (self.import_id.name or str(self.import_id.id), self.sequence)
            )

        row = self._get_row_data()
        if not row:
            raise UserError(
                _(
                    """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: Row data is empty or not valid JSON
Solution: Reload the import data from the source file, then retry the queue job"""
                )
                % (self.import_id.name or str(self.import_id.id), self.sequence)
            )

        if self._check_exclude(row, mapping):
            return True

        if self._check_ignored_code(row, mapping):
            return True
        employee_code = str(row.get(mapping.employee_column or "", "")).strip()
        employee = self._find_employee(employee_code)
        if not employee:
            raise UserError(
                _(
                    """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: Employee code '%s' is not registered in the machine's employee list
Solution: Register the employee code in the attendance machine configuration,
          correct the data in this line, then retry the queue job"""
                )
                % (
                    self.import_id.name or str(self.import_id.id),
                    self.sequence,
                    employee_code,
                )
            )

        Attendance = self.env["hr.timesheet_attendance"]  # pylint: disable=invalid-name

        if mapping.row_mode == "single":
            check_in_naive = self._extract_datetime_single(row, mapping, "in")
            check_out_naive = self._extract_datetime_single(row, mapping, "out")
            if not check_in_naive:
                raise UserError(
                    _(
                        """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: Could not parse check-in datetime from the data
Solution: Verify the datetime format in the CSV mapping matches the actual data,
          correct the data in this line, then retry the queue job"""
                    )
                    % (self.import_id.name or str(self.import_id.id), self.sequence)
                )

            check_in_utc = self._to_utc(check_in_naive)
            check_out_utc = self._to_utc(check_out_naive) if check_out_naive else False
            att_date = check_in_naive.date()

            sheet = self._find_sheet(employee, att_date)
            if not sheet:
                raise UserError(
                    _(
                        """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: No open timesheet found for employee '%s' on date %s
Solution: Create or open a timesheet for this employee covering the date,
          then retry the queue job"""
                    )
                    % (
                        self.import_id.name or str(self.import_id.id),
                        self.sequence,
                        employee.name,
                        att_date,
                    )
                )

            # Level 1: an existing record with the exact same employee,
            # date and check_in -- retrying an already-processed row.
            existing = Attendance.search(
                [
                    ("employee_id", "=", employee.id),
                    ("date", "=", att_date),
                    ("check_in", "=", check_in_utc),
                ],
                limit=1,
            )
            if existing:
                if check_out_utc and not existing.check_out:
                    self._close_attendance(existing, check_out_utc)
                else:
                    self._link_attendance(existing, "linked")
            else:
                # Level 2: a check-in-only row closes an earlier open
                # attendance for the same employee/date, regardless of
                # which import document or machine created it, instead
                # of spawning a second attendance that never closes.
                # Rows that carry both check-in and check-out skip this
                # level entirely, so a normal full-day row keeps
                # spawning its own attendance as before.
                open_attendance = (
                    self._find_open_attendance(employee, att_date, check_in_utc)
                    if not check_out_utc
                    else Attendance
                )
                if open_attendance:
                    self._close_attendance(open_attendance, check_in_utc)
                else:
                    # Level 3: nothing to merge with -- create a new
                    # attendance record.
                    att = Attendance.create(
                        self._prepare_attendance_vals(
                            employee, sheet, att_date, check_in_utc, check_out_utc
                        )
                    )
                    self._link_attendance(att, "created")

        elif mapping.row_mode == "separate":
            row_type_column = mapping.row_type_column or ""
            if row_type_column not in row:
                raise UserError(
                    _(
                        """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: Row Type Column '%s' is not present in the row data
Solution: Verify the Row Type Column configured in the CSV mapping matches
          an actual column name in the source file, then retry the queue job"""
                    )
                    % (
                        self.import_id.name or str(self.import_id.id),
                        self.sequence,
                        row_type_column,
                    )
                )
            row_type = str(row.get(row_type_column, "")).strip()
            dt_naive = self._extract_datetime_separate(row, mapping)
            if not dt_naive:
                raise UserError(
                    _(
                        """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: Could not parse datetime from the data
Solution: Verify the datetime format in the CSV mapping matches the actual data,
          correct the data in this line, then retry the queue job"""
                    )
                    % (self.import_id.name or str(self.import_id.id), self.sequence)
                )

            dt_utc = self._to_utc(dt_naive)
            att_date = dt_naive.date()

            if row_type in mapping._get_sign_value_tokens("in"):
                sheet = self._find_sheet(employee, att_date)
                if not sheet:
                    raise UserError(
                        _(
                            """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: No open timesheet found for employee '%s' on date %s
Solution: Create or open a timesheet for this employee covering the date,
          then retry the queue job"""
                        )
                        % (
                            self.import_id.name or str(self.import_id.id),
                            self.sequence,
                            employee.name,
                            att_date,
                        )
                    )

                # Check-in row: create a new attendance record
                existing = Attendance.search(
                    [
                        ("employee_id", "=", employee.id),
                        ("date", "=", att_date),
                        ("check_in", "=", dt_utc),
                    ],
                    limit=1,
                )
                if existing:
                    self._link_attendance(existing, "linked")
                else:
                    att = Attendance.create(
                        self._prepare_attendance_vals(employee, sheet, att_date, dt_utc)
                    )
                    self._link_attendance(att, "created")

            elif row_type in mapping._get_sign_value_tokens("out"):
                # Check-out row: find the most recent open attendance for this
                # employee on this date and set check_out
                existing = Attendance.search(
                    [
                        ("employee_id", "=", employee.id),
                        ("date", "=", att_date),
                        ("check_out", "=", False),
                    ],
                    order="check_in desc",
                    limit=1,
                )
                if existing:
                    self._close_attendance(existing, dt_utc)
                elif mapping.allow_sign_out_only:
                    self.attendance_id = self._create_sign_out_only_attendance(
                        employee, att_date, dt_utc
                    )
                else:
                    raise UserError(
                        _(
                            """
Context: Processing attendance import data line
Document: %s (sequence %s)
Problem: No open check-in attendance found for employee '%s' on date %s to
         match this sign-out row
Solution: Verify the check-in row was imported successfully for this
          employee and date, then retry the queue job"""
                        )
                        % (
                            self.import_id.name or str(self.import_id.id),
                            self.sequence,
                            employee.name,
                            att_date,
                        )
                    )

    def _link_attendance(self, attendance, link_type):
        """Point this line at an attendance and record how it got it.

        :param attendance: ``hr.timesheet_attendance`` record
        :param link_type: ``created``, ``closed`` or ``linked``
        """
        self.ensure_one()
        self.write(
            {
                "attendance_id": attendance.id,
                "attendance_link_type": link_type,
            }
        )

    def _close_attendance(self, attendance, check_out):
        """Write the check-out of an existing attendance and link it.

        :param attendance: ``hr.timesheet_attendance`` record this line
            did not create
        :param check_out: check-out datetime (UTC, naive) to write
        """
        self.ensure_one()
        attendance.check_out = check_out
        self._link_attendance(attendance, "closed")
        self.attendance_check_out_written = check_out

    def _is_attendance_held_elsewhere(self, attendance):
        """Tell whether another, non-cancelled import still needs it.

        Searched under ``sudo`` so record rules cannot hide another
        document that relies on the attendance.

        :param attendance: ``hr.timesheet_attendance`` record
        :return: ``True`` when a ``done`` data line of another import
            document that is not ``cancel`` points to ``attendance``
        """
        self.ensure_one()
        return bool(
            self.sudo().search_count(
                [
                    ("attendance_id", "=", attendance.id),
                    ("state", "=", "done"),
                    ("import_id", "!=", self.import_id.id),
                    ("import_id.state", "!=", "cancel"),
                ]
            )
        )

    def _cancel_attendance(self):
        """Revert what this line did to its attendance and unlink them.

        - ``created``: delete the attendance, unless a ``done`` line of
          another non-cancelled import still points to it.
        - ``closed``: clear ``check_out`` only while it still equals
          the value this line wrote.
        - ``linked`` or empty (lines processed before the link type was
          recorded): leave the attendance untouched.

        In every case ``attendance_id``, ``attendance_link_type`` and
        ``attendance_check_out_written`` of the line are cleared.
        """
        self.ensure_one()
        attendance = self.attendance_id
        link_type = self.attendance_link_type
        written = self.attendance_check_out_written
        self.write(
            {
                "attendance_id": False,
                "attendance_link_type": False,
                "attendance_check_out_written": False,
            }
        )
        if not attendance:
            # Already deleted by the job of another line of this import.
            return
        if link_type == "created":
            if not self._is_attendance_held_elsewhere(attendance):
                attendance.unlink()
        elif link_type == "closed":
            if attendance.check_out == written:
                attendance.check_out = False

    # -------------------------------------------------------------------------
    # Action methods
    # -------------------------------------------------------------------------

    def action_ignore(self):
        """Ignore the selected data lines.

        Delegates to ``_ignore`` under ``sudo``.
        """
        for record in self.sudo():
            record._ignore()

    def action_retry(self):
        """Retry processing the selected data lines.

        Delegates to ``_retry`` under ``sudo``.
        """
        for record in self.sudo():
            record._retry()

    def action_open_ignore_wizard(self):
        """Open the wizard used to fill in the ignore reason.

        Delegates to ``_open_ignore_wizard`` under ``sudo``.

        :return: an ``ir.actions.act_window`` dict
        """
        for record in self.sudo():
            result = record._open_ignore_wizard()
        return result

    def action_open_edit_data_wizard(self):
        """Open the wizard used to edit this line's raw JSON data.

        Delegates to ``_open_edit_data_wizard`` under ``sudo``.

        :return: an ``ir.actions.act_window`` dict
        """
        for record in self.sudo():
            result = record._open_edit_data_wizard()
        return result

    def _open_ignore_wizard(self):
        """Build the window action for the ignore-reason wizard.

        :return: a copy of the ignore wizard action, with
            ``default_data_id`` set in its context to this record
        """
        self.ensure_one()
        waction = self.env.ref(
            "ssi_attendance_machine.attendance_machine_import_data_ignore_action"
        ).read()[0]
        waction.update({"context": {"default_data_id": self.id}})
        return waction

    def _open_edit_data_wizard(self):
        """Build the window action for the edit-data wizard.

        :return: a copy of the edit-data wizard action, with
            ``default_data_id`` set in its context to this record
        """
        self.ensure_one()
        waction = self.env.ref(
            "ssi_attendance_machine.attendance_machine_import_data_edit_action"
        ).read()[0]
        waction.update({"context": {"default_data_id": self.id}})
        return waction

    def _ignore(self):
        """Move the line to ``ignored`` after validating its state.

        Raises ``UserError`` when the line is not in ``draft``/
        ``error`` state, or when ``ignore_reason`` is empty. Also
        forces the linked queue job to ``done`` and re-evaluates the
        parent import's completion.
        """
        self.ensure_one()
        if self.state not in ("draft", "error"):
            raise UserError(
                _(
                    """
Context: Ignoring attendance import data line
Document: %s (sequence %s)
Problem: This line is in state '%s' and cannot be ignored
Solution: Only lines in Draft or Error state can be ignored"""
                )
                % (
                    self.import_id.name or str(self.import_id.id),
                    self.sequence,
                    self.state,
                )
            )
        if not self.ignore_reason:
            raise UserError(
                _(
                    """
Context: Ignoring attendance import data line
Document: %s (sequence %s)
Problem: Ignore reason is empty
Solution: Fill in the ignore reason before ignoring this line"""
                )
                % (self.import_id.name or str(self.import_id.id), self.sequence)
            )
        self.write({"state": "ignored"})
        self._force_queue_job_done()
        self.import_id._try_action_done()

    def _retry(self):
        """Reset the line to ``draft`` and reschedule it through the
        queue instead of processing it inline.

        Clears ``error_message``, then either requeues the existing
        ``queue_job_id`` (any state except ``wait_dependencies``,
        including ``done``, so already-settled lines can be retried
        again) or enqueues a new ``_process_attendance`` job -- passed
        the import's ``done_queue_job_batch_id`` as ``job_batch`` --
        when no job is linked yet, storing the new job on
        ``queue_job_id``.

        The new job only actually joins that batch when the batch is
        still in state ``draft`` (``queue.job.create()`` only sets
        ``job_batch_id`` in that case -- see
        ``queue_job_batch/models/queue_job.py``). Once the batch has
        moved on (``enqueued``/``progress``/``finished``), the job is
        created standing outside any batch, and its eventual
        completion will not by itself re-evaluate the import: nothing
        calls ``check_state()`` on a batch no job belongs to, and a
        batch already ``finished`` no-ops on ``check_state()`` even if
        it did. Resolving such a line depends on the scheduled sweep,
        ``_cron_try_action_done()``, rather than on batch/job wiring.

        Does not call ``import_id._try_action_done()``: the document
        cannot be considered finished while a retry has merely been
        scheduled, not actually run.

        :raises UserError: when the user may not retry the import
        """
        self.ensure_one()
        self.import_id._check_retry_error_policy()
        self.write({"state": "draft", "error_message": False})
        if self.queue_job_id:
            self.queue_job_id.requeue()
        else:
            description = f"Process attendance import data line ID {self.id}"
            job = (
                self.with_context(job_batch=self.import_id.done_queue_job_batch_id)
                .with_delay(description=_(description))
                ._process_attendance()
            )
            self.queue_job_id = job.db_record().id

    def _force_queue_job_done(self):
        """Force this line's queue job to ``done`` if not already.

        Lines created before ``queue_job_id`` was tracked have no job
        link here; those are swept up separately by the import's
        ``_force_pending_queue_job_done``.

        :return: ``True``
        """
        self.ensure_one()
        if self.queue_job_id:
            if self.queue_job_id.state != "done":
                self.queue_job_id.button_done()
            return True
        # Lines created before queue_job_id was tracked have no job link here.
        # The import-level _force_pending_queue_job_done() sweeps those up.
        return True
