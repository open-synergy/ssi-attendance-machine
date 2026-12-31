# Reset Code — Attendance Machine CSV Mapping

> **Module:** `ssi_attendance_machine`
>
> **Model:** `attendance_machine_csv_mapping`
>
> **Menu:** Human Resource > Configuration > Attendance Machine > Attendance Machine CSV
> Mappings
>
> **Actor:** user in group _Attendance Machine CSV Mapping_
>
> **Requires:** `01-create`

## Pre-Condition

- **Record:** One or more records exist.
- **Access:** User is in group _Attendance Machine CSV Mapping_.

## Flow

1. Open the **Human Resource > Configuration > Attendance Machine > Attendance Machine
   CSV Mappings** menu.
2. Select one or more records whose code will be reset (check the checkbox).
3. Click the **Reset code** button that appears above the list. The action runs
   immediately — this button does not show a confirmation dialog.

## Post-Condition

- **Code** of the selected records returns to **/**.
- The list is refreshed and the selection is cleared; the **Reset code** button no
  longer appears above the list.
- The records become eligible for automatic code assignment the next time **Generate
  Code** is used (see `01-create` and `02-edit`), or the field can be filled in
  manually.
