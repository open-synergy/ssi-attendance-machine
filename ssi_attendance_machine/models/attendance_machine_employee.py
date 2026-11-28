# Copyright 2024 OpenSynergy Indonesia
# Copyright 2024 PT. Simetri Sinergi Indonesia
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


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
