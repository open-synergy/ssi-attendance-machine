# Copyright 2024 OpenSynergy Indonesia
# Copyright 2024 PT. Simetri Sinergi Indonesia
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.osv import expression


class AttendanceMachineEmployee(models.Model):  # pylint: disable=too-few-public-methods
    """
    Maps an employee to an attendance machine along with their machine-specific
    employee code used in the attendance file. A code can instead be flagged
    as ignored on this machine, in which case no employee is needed.
    """

    _name = "attendance_machine.employee"
    _description = "Attendance Machine - Employee"
    _order = "machine_id, sequence"

    machine_id = fields.Many2one(
        string="# Machine",
        comodel_name="attendance_machine",
        required=True,
        ondelete="cascade",
        help="The attendance machine this employee is registered on.",
    )
    sequence = fields.Integer(
        string="Sequence",
        required=True,
        default=5,
        help="Display sequence.",
    )
    employee_id = fields.Many2one(
        string="Employee",
        comodel_name="hr.employee",
        required=False,
        ondelete="restrict",
        help=(
            "The employee record in Odoo. Required unless the employee code "
            "is flagged as ignored."
        ),
    )
    employee_code = fields.Char(
        string="Employee Code",
        help=(
            "The employee identifier as recorded in the attendance machine file. "
            "This code is used to match file rows to the employee record."
        ),
    )
    ignore_code = fields.Boolean(
        string="Ignore",
        default=False,
        help=(
            "Check to ignore this employee code on this machine. Import rows "
            "with this code are marked as ignored instead of failing."
        ),
    )
    ignore_reason = fields.Text(
        string="Ignore Reason",
        help="Why this employee code is ignored. Required when Ignore is checked.",
    )

    def name_get(self):
        """Display a line as its code followed by the employee name.

        :return: list of ``(id, display_name)`` tuples, one per record,
            formatted ``<employee_code or '/'> - <employee name>``
        """
        result = []
        for record in self:
            name = "%s - %s" % (
                record.employee_code or "/",
                record.employee_id.name or "",
            )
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
        """Search lines by machine employee code or employee name.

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
            ("employee_code", operator, name),
            ("employee_id.name", operator, name),
        ]
        return self._search(
            expression.AND([domain, args or []]),
            limit=limit,
            access_rights_uid=name_get_uid,
        )

    @api.constrains("ignore_code", "employee_id", "ignore_reason")
    def _constrains_ignore_code(self):
        """Validate employee and reason against the ignore flag.

        Without the ignore flag the employee is mandatory; with the
        flag the ignore reason is mandatory.

        :raises ValidationError: when the required field is missing
        """
        for record in self:
            if not record.ignore_code and not record.employee_id:
                raise ValidationError(
                    _(
                        """
Context: Save attendance machine employee
Database ID: %s
Problem: Employee is empty and the employee code is not ignored
Solution: Select an employee, or check Ignore and fill in the ignore reason"""
                    )
                    % record.id
                )
            if record.ignore_code and not (record.ignore_reason or "").strip():
                raise ValidationError(
                    _(
                        """
Context: Save attendance machine employee
Database ID: %s
Problem: Ignore is checked but the ignore reason is empty
Solution: Fill in the ignore reason, or uncheck Ignore"""
                    )
                    % record.id
                )
