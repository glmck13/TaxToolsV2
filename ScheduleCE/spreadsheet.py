#!/usr/bin/env python3
import io
import json
import sys
import openpyxl
from openpyxl.comments import Comment
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Font, PatternFill


def build_excel_organizer(json_path: str, output_xlsx_path: str):
    # 1. Load JSON safely from file or stdin
    try:
        if json_path == "-":
            raw_input = sys.stdin.read()
            if not raw_input.strip():
                sys.stderr.write("No JSON received on stdin. Skipping Excel generation.\n")
                sys.exit(0)
            data = json.loads(raw_input)
        else:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
    except Exception as e:
        sys.stderr.write(f"Error loading JSON input: {e}\n")
        sys.exit(1)

    wb = openpyxl.Workbook()
    created_sheets = []

    # Styling definitions
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    subhead_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    subhead_font = Font(name="Calibri", size=10, bold=True, color="334155")
    muted_font = Font(name="Calibri", size=10, italic=True, color="64748B")
    title_font = Font(name="Calibri", size=14, bold=True, color="1E3A8A")
    bold_font = Font(name="Calibri", size=11, bold=True)

    # Human-assist cue styles
    warn_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")  # Soft amber
    err_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")   # Soft red
    err_font = Font(name="Calibri", size=10, bold=True, color="991B1B")

    currency_fmt = '$#,##0.00;($#,##0.00);"-"'

    def style_header_row(ws, row_idx: int, headers: list):
        for col_idx, text in enumerate(headers, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=text)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center" if col_idx > 1 else "left")

    def flag_cell(cell, message: str, is_error: bool = False):
        cell.fill = err_fill if is_error else warn_fill
        if is_error:
            cell.font = err_font
        comment = Comment(message, "Extraction Check")
        comment.width = 240
        comment.height = 65
        cell.comment = comment

    def check_expense_anomaly(cell, val, label: str):
        if not isinstance(val, (int, float)):
            return
        if val < 0:
            flag_cell(cell, f"Negative amount (${val:,.2f}) extracted for {label}. Verify against return.")
        elif 0 < val < 25:
            flag_cell(
                cell,
                f"Unusually small amount (${val:,.2f}) for {label}. Confirm it wasn't shifted from a line number.",
            )

    def add_reconciliation_rows(ws, row_idx: int, calc_total_row: int, itemized_sum: float, pdf_total_val):
        # Row 1: Literal total extracted from the PDF return
        ws.cell(row=row_idx, column=1, value="  PDF Return Total (Verification)").font = muted_font
        pdf_cell = ws.cell(row=row_idx, column=2, value=pdf_total_val)
        pdf_cell.number_format = currency_fmt
        pdf_cell.font = muted_font
        pdf_row = row_idx
        row_idx += 1

        # Row 2: Live Excel formula showing any discrepancy between itemized sum & PDF total
        ws.cell(row=row_idx, column=1, value="  Extraction Variance (Should be $0)").font = muted_font
        var_cell = ws.cell(row=row_idx, column=2, value=f"=ROUND(B{calc_total_row}-B{pdf_row}, 2)")
        var_cell.number_format = currency_fmt
        var_cell.font = muted_font

        # Dynamic conditional formatting if user edits numbers in Excel
        ws.conditional_formatting.add(
            f"B{row_idx}",
            CellIsRule(operator="notEqual", formula=["0"], fill=err_fill, font=err_font),
        )

        # Static visual highlight & comment on initial generation
        if pdf_total_val is None:
            flag_cell(pdf_cell, "Total Expenses line was blank on the PDF; verify itemized entries manually.")
        elif isinstance(pdf_total_val, (int, float)) and abs(itemized_sum - pdf_total_val) > 1.0:
            flag_cell(
                var_cell,
                f"Itemized sum (${itemized_sum:,.2f}) differs from PDF total (${pdf_total_val:,.2f}). Check for missed/shifted lines.",
                is_error=True,
            )

        return row_idx + 1

    # -------------------------------------------------------------------------
    # SCHEDULE E PART I: RENTAL REAL ESTATE & ROYALTIES
    # -------------------------------------------------------------------------
    schedule_e = data.get("schedule_e") or {}
    properties = schedule_e.get("rental_properties") or []

    if properties:
        ws_e = wb.create_sheet(title="Schedule E - Rental")
        created_sheets.append(ws_e)
        ws_e.views.sheetView[0].showGridLines = True

        row = 1
        ws_e.cell(row=row, column=1, value="Tax Year Input Organizer - Schedule E (Part I)").font = title_font
        row += 2

        for i, prop in enumerate(properties):
            prop = prop or {}
            addr = prop.get("property_address") or f"Property {prop.get('property_letter', i+1)}"
            letter = prop.get("property_letter", chr(65 + i))
            p_type = prop.get("property_type") or "N/A"

            meta_parts = [p_type]
            if prop.get("fair_rental_days") is not None:
                meta_parts.append(f"Rental Days: {prop['fair_rental_days']}")
            if prop.get("personal_use_days") is not None:
                meta_parts.append(f"Personal Days: {prop['personal_use_days']}")
            if prop.get("qualified_joint_venture"):
                meta_parts.append("QJV")

            ws_e.cell(row=row, column=1, value=f"Property {letter}: {addr} ({' | '.join(meta_parts)})").font = bold_font
            row += 1

            style_header_row(ws_e, row, ["Category / Line Item", "Prior Year Data", "Current Year Input"])
            row += 1

            # Line 3: Rents Received
            rents_val = prop.get("rents_received")
            royalties_val = prop.get("royalties_received")
            ws_e.cell(row=row, column=1, value="Line 3: Rents Received").font = bold_font
            c_prior = ws_e.cell(row=row, column=2, value=rents_val)
            c_prior.number_format = currency_fmt
            c_prior.font = bold_font
            if (
                (rents_val is None or rents_val == 0)
                and (royalties_val is None or royalties_val == 0)
                and prop.get("total_expenses")
            ):
                flag_cell(
                    c_prior,
                    "No rents or royalties reported despite active expenses. Confirm property was vacant/unrented.",
                )
            c_curr = ws_e.cell(row=row, column=3)
            c_curr.number_format = currency_fmt
            row += 1

            # Line 4: Royalties Received (shown when present or property is Royalties)
            if royalties_val is not None or p_type == "Royalties":
                ws_e.cell(row=row, column=1, value="Line 4: Royalties Received").font = bold_font
                r_prior = ws_e.cell(row=row, column=2, value=royalties_val)
                r_prior.number_format = currency_fmt
                r_prior.font = bold_font
                r_curr = ws_e.cell(row=row, column=3)
                r_curr.number_format = currency_fmt
                row += 1

            # Expense Subheader
            ws_e.cell(row=row, column=1, value="Standard Itemized Expenses").font = subhead_font
            for col_i in range(1, 4):
                ws_e.cell(row=row, column=col_i).fill = subhead_fill
            row += 1

            expenses = prop.get("expenses") or {}
            expense_fields = [
                ("advertising", "Line 5: Advertising"),
                ("auto_and_travel", "Line 6: Auto and Travel"),
                ("cleaning_and_maintenance", "Line 7: Cleaning and Maintenance"),
                ("commissions", "Line 8: Commissions"),
                ("insurance", "Line 9: Insurance"),
                ("legal_and_professional_fees", "Line 10: Legal & Professional Fees"),
                ("management_fees", "Line 11: Management Fees"),
                ("mortgage_interest_paid_to_banks", "Line 12: Mortgage Interest (Banks)"),
                ("other_interest", "Line 13: Other Interest"),
                ("repairs", "Line 14: Repairs"),
                ("supplies", "Line 15: Supplies"),
                ("taxes", "Line 16: Taxes"),
                ("utilities", "Line 17: Utilities"),
                ("depreciation_or_depletion", "Line 18: Depreciation / Depletion"),
            ]

            start_exp_row = row
            itemized_sum = 0.0
            for key, label in expense_fields:
                val = expenses.get(key)
                if isinstance(val, (int, float)):
                    itemized_sum += val
                ws_e.cell(row=row, column=1, value=label)
                p_val = ws_e.cell(row=row, column=2, value=val)
                p_val.number_format = currency_fmt
                check_expense_anomaly(p_val, val, label)
                c_val = ws_e.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            # Breakdown of Other Expenses (Line 19)
            other_detail = expenses.get("other_expenses_detail") or []
            other_total = expenses.get("other_expenses_total")
            if other_detail:
                for item in other_detail:
                    desc = item.get("description", "Other Expense")
                    amt = item.get("amount")
                    if isinstance(amt, (int, float)):
                        itemized_sum += amt
                    ws_e.cell(row=row, column=1, value=f"  Line 19: {desc}")
                    p_val = ws_e.cell(row=row, column=2, value=amt)
                    p_val.number_format = currency_fmt
                    check_expense_anomaly(p_val, amt, desc)
                    c_val = ws_e.cell(row=row, column=3)
                    c_val.number_format = currency_fmt
                    row += 1
            elif isinstance(other_total, (int, float)):
                itemized_sum += other_total
                ws_e.cell(row=row, column=1, value="Line 19: Other Expenses Total")
                p_val = ws_e.cell(row=row, column=2, value=other_total)
                p_val.number_format = currency_fmt
                check_expense_anomaly(p_val, other_total, "Line 19: Other Expenses Total")
                c_val = ws_e.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            # Add 2 Blank Input Rows for New Categories
            for idx in range(2):
                ws_e.cell(row=row, column=1, value=f"  [Add New Expense #{idx+1}]")
                ws_e.cell(row=row, column=2, value="-").alignment = Alignment(horizontal="right")
                c_val = ws_e.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            end_exp_row = row - 1

            # Total Expenses Row
            ws_e.cell(row=row, column=1, value="Line 20: Total Expenses").font = bold_font
            t_prior = ws_e.cell(row=row, column=2, value=f"=SUM(B{start_exp_row}:B{end_exp_row})")
            t_prior.number_format = currency_fmt
            t_prior.font = bold_font

            t_curr = ws_e.cell(row=row, column=3, value=f"=SUM(C{start_exp_row}:C{end_exp_row})")
            t_curr.number_format = currency_fmt
            t_curr.font = bold_font
            calc_row = row
            row += 1

            row = add_reconciliation_rows(ws_e, row, calc_row, itemized_sum, prop.get("total_expenses"))

            # Line 21 & Line 22 Net Income / Loss Summary
            line21 = prop.get("income_or_loss_before_limitations")
            if line21 is not None:
                ws_e.cell(row=row, column=1, value="Line 21: Net Income / (Loss) Before Limits").font = bold_font
                l21_cell = ws_e.cell(row=row, column=2, value=line21)
                l21_cell.number_format = currency_fmt
                l21_cell.font = bold_font
                row += 1

            line22 = prop.get("deductible_rental_real_estate_loss_after_form_8582")
            if line22 is not None:
                ws_e.cell(row=row, column=1, value="Line 22: Deductible Loss (Form 8582)").font = muted_font
                l22_cell = ws_e.cell(row=row, column=2, value=line22)
                l22_cell.number_format = currency_fmt
                l22_cell.font = muted_font
                row += 1

            row += 2

    # -------------------------------------------------------------------------
    # SCHEDULE E PARTS II–V: K-1 ENTITIES, TRUSTS, REMICS & SUMMARY
    # -------------------------------------------------------------------------
    k1_entities = schedule_e.get("partnerships_and_s_corps") or []
    trusts = schedule_e.get("estates_and_trusts") or []
    remics = schedule_e.get("remics") or []
    has_part5_data = any(
        schedule_e.get(k) is not None
        for k in (
            "net_farm_rental_income_loss",
            "total_schedule_e_income_loss",
            "farming_and_fishing_income_reconciliation",
            "real_estate_professional_income_loss",
        )
    )

    if k1_entities or trusts or remics or has_part5_data:
        ws_e2 = wb.create_sheet(title="Schedule E - K-1 & Summary")
        created_sheets.append(ws_e2)
        ws_e2.views.sheetView[0].showGridLines = True

        row = 1
        ws_e2.cell(row=row, column=1, value="Tax Year Input Organizer - Schedule E (Parts II–V)").font = title_font
        row += 2

        # Part II: Partnerships and S Corporations
        for i, ent in enumerate(k1_entities):
            ent = ent or {}
            e_letter = ent.get("entity_letter") or chr(65 + i)
            e_name = ent.get("name") or f"Entity {e_letter}"
            e_type_code = ent.get("entity_type")
            e_type_label = (
                "S Corporation"
                if e_type_code == "S"
                else "Partnership"
                if e_type_code == "P"
                else (e_type_code or "K-1 Entity")
            )

            flags = [e_type_label]
            if ent.get("is_foreign_partnership"):
                flags.append("Foreign")
            if ent.get("basis_computation_required"):
                flags.append("Basis Req.")
            if ent.get("any_amount_not_at_risk"):
                flags.append("Not At-Risk")

            ws_e2.cell(
                row=row,
                column=1,
                value=f"Part II ({e_letter}): {e_name} ({' | '.join(flags)})",
            ).font = bold_font
            row += 1

            style_header_row(ws_e2, row, ["Schedule K-1 Line Item", "Prior Year Data", "Current Year Input"])
            row += 1

            k1_fields = [
                ("passive_loss_allowed", "Line 28(g): Passive Loss Allowed (Form 8582)"),
                ("passive_income", "Line 28(h): Passive Income (Schedule K-1)"),
                ("nonpassive_loss_allowed", "Line 28(i): Nonpassive Loss Allowed (K-1)"),
                ("section_179_deduction", "Line 28(j): Section 179 Expense Deduction"),
                ("nonpassive_income", "Line 28(k): Nonpassive Income (Schedule K-1)"),
            ]
            for key, label in k1_fields:
                val = ent.get(key)
                ws_e2.cell(row=row, column=1, value=label)
                p_val = ws_e2.cell(row=row, column=2, value=val)
                p_val.number_format = currency_fmt
                c_val = ws_e2.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            row += 1

        if schedule_e.get("total_partnership_and_s_corp_income_loss") is not None:
            ws_e2.cell(row=row, column=1, value="Line 32: Total Partnership & S Corp Income / (Loss)").font = bold_font
            p32 = ws_e2.cell(row=row, column=2, value=schedule_e.get("total_partnership_and_s_corp_income_loss"))
            p32.number_format = currency_fmt
            p32.font = bold_font
            c32 = ws_e2.cell(row=row, column=3)
            c32.number_format = currency_fmt
            row += 2

        # Part III: Estates and Trusts
        for i, est in enumerate(trusts):
            est = est or {}
            t_letter = est.get("entity_letter") or chr(65 + i)
            t_name = est.get("name") or f"Estate / Trust {t_letter}"

            ws_e2.cell(row=row, column=1, value=f"Part III ({t_letter}): {t_name}").font = bold_font
            row += 1

            style_header_row(ws_e2, row, ["Estate / Trust Line Item", "Prior Year Data", "Current Year Input"])
            row += 1

            trust_fields = [
                ("passive_deduction_or_loss_allowed", "Line 33(c): Passive Deduction / Loss Allowed"),
                ("passive_income", "Line 33(d): Passive Income (Schedule K-1)"),
                ("nonpassive_deduction_or_loss", "Line 33(e): Nonpassive Deduction / Loss"),
                ("other_nonpassive_income", "Line 33(f): Other Nonpassive Income"),
            ]
            for key, label in trust_fields:
                val = est.get(key)
                ws_e2.cell(row=row, column=1, value=label)
                p_val = ws_e2.cell(row=row, column=2, value=val)
                p_val.number_format = currency_fmt
                c_val = ws_e2.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            row += 1

        if schedule_e.get("total_estate_and_trust_income_loss") is not None:
            ws_e2.cell(row=row, column=1, value="Line 37: Total Estate & Trust Income / (Loss)").font = bold_font
            p37 = ws_e2.cell(row=row, column=2, value=schedule_e.get("total_estate_and_trust_income_loss"))
            p37.number_format = currency_fmt
            p37.font = bold_font
            c37 = ws_e2.cell(row=row, column=3)
            c37.number_format = currency_fmt
            row += 2

        # Part IV: REMICs
        for i, remic in enumerate(remics):
            remic = remic or {}
            r_name = remic.get("name") or f"REMIC {i+1}"

            ws_e2.cell(row=row, column=1, value=f"Part IV: {r_name}").font = bold_font
            row += 1

            style_header_row(ws_e2, row, ["REMIC Line Item", "Prior Year Data", "Current Year Input"])
            row += 1

            remic_fields = [
                ("excess_inclusion", "Line 38(c): Excess Inclusion (Schedule Q, 2c)"),
                ("taxable_income_or_net_loss", "Line 38(d): Taxable Income / (Net Loss)"),
                ("income", "Line 38(e): Income (Schedule Q, 3b)"),
            ]
            for key, label in remic_fields:
                val = remic.get(key)
                ws_e2.cell(row=row, column=1, value=label)
                p_val = ws_e2.cell(row=row, column=2, value=val)
                p_val.number_format = currency_fmt
                c_val = ws_e2.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            row += 1

        # Part V: Summary
        if has_part5_data or schedule_e.get("total_rental_real_estate_income_loss") is not None:
            ws_e2.cell(row=row, column=1, value="Part V: Schedule E Summary").font = bold_font
            row += 1
            style_header_row(ws_e2, row, ["Summary Line Item", "Prior Year Data", "Current Year Input"])
            row += 1

            summary_fields = [
                ("total_rental_real_estate_income_loss", "Line 26: Total Rental & Royalty Income / (Loss)"),
                ("total_partnership_and_s_corp_income_loss", "Line 32: Total Partnership & S Corp Income / (Loss)"),
                ("total_estate_and_trust_income_loss", "Line 37: Total Estate & Trust Income / (Loss)"),
                ("total_remic_income_loss", "Line 39: Total REMIC Income / (Loss)"),
                ("net_farm_rental_income_loss", "Line 40: Net Farm Rental Income / (Loss) (Form 4835)"),
                ("total_schedule_e_income_loss", "Line 41: Total Schedule E Income / (Loss)"),
            ]
            for key, label in summary_fields:
                val = schedule_e.get(key)
                if val is not None or key == "total_schedule_e_income_loss":
                    is_total_line = key == "total_schedule_e_income_loss"
                    lbl_cell = ws_e2.cell(row=row, column=1, value=label)
                    p_val = ws_e2.cell(row=row, column=2, value=val)
                    p_val.number_format = currency_fmt
                    c_val = ws_e2.cell(row=row, column=3)
                    c_val.number_format = currency_fmt
                    if is_total_line:
                        lbl_cell.font = bold_font
                        p_val.font = bold_font
                    row += 1

    # -------------------------------------------------------------------------
    # SCHEDULE C: BUSINESSES
    # -------------------------------------------------------------------------
    schedule_c_list = data.get("schedule_c_businesses") or []
    if schedule_c_list:
        ws_c = wb.create_sheet(title="Schedule C - Business")
        created_sheets.append(ws_c)
        ws_c.views.sheetView[0].showGridLines = True

        row = 1
        ws_c.cell(row=row, column=1, value="Tax Year Input Organizer - Schedule C").font = title_font
        row += 2

        for i, biz in enumerate(schedule_c_list):
            biz = biz or {}
            b_name = (
                biz.get("business_name")
                or biz.get("principal_business_activity")
                or f"Business {i+1}"
            )
            b_code = biz.get("business_code") or "N/A"
            method = biz.get("accounting_method") or "N/A"

            ws_c.cell(row=row, column=1, value=f"Business: {b_name} (Code: {b_code} | Method: {method})").font = bold_font
            row += 1

            style_header_row(ws_c, row, ["Income & Expenses", "Prior Year Data", "Current Year Input"])
            row += 1

            # Part I: Income Rows
            income_fields = [
                ("gross_receipts_or_sales", "Line 1: Gross Receipts or Sales", True),
                ("returns_and_allowances", "Line 2: Returns and Allowances", False),
                ("cost_of_goods_sold", "Line 4: Cost of Goods Sold", False),
                ("other_income", "Line 6: Other Income", False),
                ("gross_income", "Line 7: Gross Income", True),
            ]
            for key, label, is_bold in income_fields:
                val = biz.get(key)
                if val is not None or key in ("gross_receipts_or_sales", "gross_income"):
                    lbl_cell = ws_c.cell(row=row, column=1, value=label)
                    c_prior = ws_c.cell(row=row, column=2, value=val)
                    c_prior.number_format = currency_fmt
                    c_curr = ws_c.cell(row=row, column=3)
                    c_curr.number_format = currency_fmt
                    if is_bold:
                        lbl_cell.font = bold_font
                        c_prior.font = bold_font
                    row += 1

            # Itemized Expenses Subheader
            ws_c.cell(row=row, column=1, value="Itemized Expenses").font = subhead_font
            for col_i in range(1, 4):
                ws_c.cell(row=row, column=col_i).fill = subhead_fill
            row += 1

            expenses = biz.get("expenses") or {}
            biz_expense_fields = [
                ("advertising", "Line 8: Advertising"),
                ("car_and_truck_expenses", "Line 9: Car & Truck Expenses"),
                ("commissions_and_fees", "Line 10: Commissions & Fees"),
                ("contract_labor", "Line 11: Contract Labor"),
                ("depletion", "Line 12: Depletion"),
                ("depreciation_and_sec_179", "Line 13: Depreciation & Sec 179"),
                ("employee_benefit_programs", "Line 14: Employee Benefit Programs"),
                ("insurance_other_than_health", "Line 15: Insurance (Other than Health)"),
                ("interest_mortgage", "Line 16a: Mortgage Interest"),
                ("interest_other", "Line 16b: Other Interest"),
                ("legal_and_professional_services", "Line 17: Legal & Professional Services"),
                ("office_expense", "Line 18: Office Expense"),
                ("pension_and_profit_sharing_plans", "Line 19: Pension & Profit Sharing"),
                ("rent_vehicles_machinery", "Line 20a: Rent (Vehicles/Machinery)"),
                ("rent_other_business_property", "Line 20b: Rent (Other Property)"),
                ("repairs_and_maintenance", "Line 21: Repairs & Maintenance"),
                ("supplies", "Line 22: Supplies"),
                ("taxes_and_licenses", "Line 23: Taxes & Licenses"),
                ("travel", "Line 24a: Travel"),
                ("deductible_meals", "Line 24b: Deductible Meals"),
                ("utilities", "Line 25: Utilities"),
                ("wages", "Line 26: Wages"),
                ("energy_efficient_commercial_buildings_deduction", "Line 27a: Energy Efficient Buildings (Form 7205)"),
            ]

            start_exp_row = row
            itemized_sum = 0.0
            for key, label in biz_expense_fields:
                val = expenses.get(key)
                if isinstance(val, (int, float)):
                    itemized_sum += val
                ws_c.cell(row=row, column=1, value=label)
                p_val = ws_c.cell(row=row, column=2, value=val)
                p_val.number_format = currency_fmt
                check_expense_anomaly(p_val, val, label)
                c_val = ws_c.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            # Breakdown of Other Expenses (Line 27b / Part V)
            other_detail = expenses.get("other_expenses_detail") or []
            other_total = expenses.get("other_expenses_total")
            if other_detail:
                for item in other_detail:
                    desc = item.get("description", "Other Expense")
                    amt = item.get("amount")
                    if isinstance(amt, (int, float)):
                        itemized_sum += amt
                    ws_c.cell(row=row, column=1, value=f"  Line 27b: {desc}")
                    p_val = ws_c.cell(row=row, column=2, value=amt)
                    p_val.number_format = currency_fmt
                    check_expense_anomaly(p_val, amt, desc)
                    c_val = ws_c.cell(row=row, column=3)
                    c_val.number_format = currency_fmt
                    row += 1
            elif isinstance(other_total, (int, float)):
                itemized_sum += other_total
                ws_c.cell(row=row, column=1, value="Line 27b: Other Expenses Total")
                p_val = ws_c.cell(row=row, column=2, value=other_total)
                p_val.number_format = currency_fmt
                check_expense_anomaly(p_val, other_total, "Line 27b: Other Expenses Total")
                c_val = ws_c.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            # Add 2 Blank Input Rows
            for idx in range(2):
                ws_c.cell(row=row, column=1, value=f"  [Add New Expense #{idx+1}]")
                ws_c.cell(row=row, column=2, value="-").alignment = Alignment(horizontal="right")
                c_val = ws_c.cell(row=row, column=3)
                c_val.number_format = currency_fmt
                row += 1

            end_exp_row = row - 1

            # Total Expenses Row (Line 28)
            ws_c.cell(row=row, column=1, value="Line 28: Total Expenses").font = bold_font
            t_prior = ws_c.cell(row=row, column=2, value=f"=SUM(B{start_exp_row}:B{end_exp_row})")
            t_prior.number_format = currency_fmt
            t_prior.font = bold_font

            t_curr = ws_c.cell(row=row, column=3, value=f"=SUM(C{start_exp_row}:C{end_exp_row})")
            t_curr.number_format = currency_fmt
            t_curr.font = bold_font
            calc_row = row
            row += 1

            # Home Office Expense (Line 30) - kept separate from Line 28 per IRS form
            home_office = biz.get("expenses_for_business_use_of_home")
            if home_office is not None:
                ws_c.cell(row=row, column=1, value="Line 30: Business Use of Home")
                ho_prior = ws_c.cell(row=row, column=2, value=home_office)
                ho_prior.number_format = currency_fmt
                ho_curr = ws_c.cell(row=row, column=3)
                ho_curr.number_format = currency_fmt
                row += 1

            row = add_reconciliation_rows(ws_c, row, calc_row, itemized_sum, biz.get("total_expenses"))

            # Net Profit or Loss (Line 31)
            net_pl = biz.get("net_profit_or_loss")
            if net_pl is not None:
                ws_c.cell(row=row, column=1, value="Line 31: Net Profit or (Loss)").font = bold_font
                nl_prior = ws_c.cell(row=row, column=2, value=net_pl)
                nl_prior.number_format = currency_fmt
                nl_prior.font = bold_font
                row += 1

            row += 2

    # -------------------------------------------------------------------------
    # WORKBOOK CLEANUP & ACTIVE SHEET ASSIGNMENT
    # -------------------------------------------------------------------------
    if not created_sheets:
        sys.stderr.write("No Schedule C or Schedule E data found in JSON. Skipping Excel generation.\n")
        sys.exit(0)

    if "Sheet" in wb.sheetnames:
        wb.remove(wb["Sheet"])
    wb.active = created_sheets[0]

    # Auto-adjust column widths across all sheets
    for ws in wb.worksheets:
        ws.column_dimensions["A"].width = 48
        ws.column_dimensions["B"].width = 22
        ws.column_dimensions["C"].width = 22
        ws.freeze_panes = "A5"

    # Output to File or Stdout
    if output_xlsx_path == "-":
        stream_buffer = io.BytesIO()
        wb.save(stream_buffer)
        sys.stdout.buffer.write(stream_buffer.getvalue())
        sys.stdout.buffer.flush()
    else:
        wb.save(output_xlsx_path)
        sys.stderr.write(f"Successfully generated Excel organizer: '{output_xlsx_path}'\n")


if __name__ == "__main__":
    json_path = sys.argv[1] if len(sys.argv) > 1 else "-"
    output_path = sys.argv[2] if len(sys.argv) > 2 else "Tax_Organizer.xlsx"
    build_excel_organizer(json_path, output_path)