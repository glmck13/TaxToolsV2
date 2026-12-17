#!/usr/bin/env python3

import argparse
import html
import json
import sys


def format_currency(val):
    if val is None:
        return ""
    return f"${val:,.2f}" if val >= 0 else f"(${abs(val):,.2f})"


def generate_html_organizer(json_input: str, output_html_path: str):
    try:
        if json_input == "-":
            # Read directly from sys.stdin without reconfiguring the buffer
            raw_input = sys.stdin.read()
            if not raw_input.strip():
                sys.stderr.write("No JSON received on stdin. Skipping HTML generation.\n")
                sys.exit(0)
            data = json.loads(raw_input)
        else:
            with open(json_input, "r", encoding="utf-8") as f:
                data = json.load(f)
    except Exception as e:
        input_name = "stdin" if json_input == "-" else f"file '{json_input}'"
        sys.stderr.write(f"Error loading JSON from {input_name}: {e}\n")
        sys.exit(1)

    schedule_e = data.get("schedule_e") or {}
    properties = schedule_e.get("rental_properties") or []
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
    has_sched_e_part2_to_5 = bool(k1_entities or trusts or remics or has_part5_data)
    schedule_c_list = data.get("schedule_c_businesses") or []

    if not (properties or has_sched_e_part2_to_5 or schedule_c_list):
        sys.stderr.write("No Schedule C or Schedule E data found in JSON. Skipping HTML generation.\n")
        sys.exit(0)

    html_content = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Tax Year Organizer & Input Sheet</title>
    <style>
        :root {
            --primary: #1e3a8a;
            --border: #cbd5e1;
            --bg-alt: #f8fafc;
            --text: #0f172a;
        }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            color: var(--text);
            margin: 0;
            padding: 20px;
            background-color: #f1f5f9;
        }
        .container {
            max-width: 900px;
            margin: 0 auto;
            background: #ffffff;
            padding: 30px;
            border-radius: 8px;
            box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1);
        }
        h1 {
            color: var(--primary);
            margin-top: 0;
            border-bottom: 2px solid var(--primary);
            padding-bottom: 10px;
            font-size: 24px;
        }
        h2 {
            color: #334155;
            font-size: 18px;
            margin-top: 25px;
            margin-bottom: 10px;
            background: #e2e8f0;
            padding: 8px 12px;
            border-radius: 4px;
        }
        .instruction-box {
            background-color: #eff6ff;
            border-left: 4px solid #3b82f6;
            padding: 12px 16px;
            margin-bottom: 20px;
            font-size: 14px;
        }
        .notice-note {
            font-size: 12px;
            color: #92400e;
            background-color: #fef3c7;
            padding: 4px 8px;
            border-radius: 4px;
            display: inline-block;
            margin-top: 4px;
        }
        table {
            width: 100%;
            border-collapse: collapse;
            margin-bottom: 20px;
            font-size: 14px;
        }
        th, td {
            border: 1px solid var(--border);
            padding: 8px 12px;
            text-align: left;
        }
        th {
            background-color: var(--bg-alt);
            font-weight: 600;
        }
        .col-label { width: 45%; }
        .col-prior { width: 25%; text-align: right; background-color: #fafafa; color: #475569; }
        .col-input { width: 30%; }

        input[type="text"], input[type="number"] {
            width: 100%;
            padding: 6px 8px;
            box-sizing: border-box;
            border: 1px solid #94a3b8;
            border-radius: 4px;
            font-size: 14px;
        }
        input[type="number"] { text-align: right; }

        .section-subhead {
            background: #f1f5f9;
            font-weight: bold;
            font-size: 12px;
            color: #334155;
        }
        .summary-row td {
            background-color: #f8fafc;
            font-weight: 600;
        }
        .muted-row td {
            color: #64748b;
            font-style: italic;
        }

        .page-break { page-break-before: always; }

        /* Print Specific Styles */
        @media print {
            body { background: #fff; padding: 0; }
            .container { box-shadow: none; padding: 0; max-width: 100%; }
            .no-print { display: none; }
            input { border: 1px solid #cbd5e1 !important; background: transparent; }
        }
    </style>
</head>
<body>

<div class="container">
    <h1>Tax Data Input Organizer</h1>
    <div class="instruction-box">
        <strong>Instructions for Client:</strong> Please review your prior tax year financial figures in the center column. Enter your current tax year amounts in the right-hand column. You can fill this out directly on your computer and save/email the completed file, or print it out.
    </div>
"""

    has_prior_section = False

    # -------------------------------------------------------------------------
    # SCHEDULE E PART I: RENTAL REAL ESTATE & ROYALTIES
    # -------------------------------------------------------------------------
    if properties:
        has_prior_section = True
        html_content += "<h1>Schedule E - Rental Real Estate &amp; Royalties (Part I)</h1>"
        for i, prop in enumerate(properties):
            prop = prop or {}
            raw_addr = prop.get("property_address") or f"Property {prop.get('property_letter', i+1)}"
            addr = html.escape(str(raw_addr))
            p_type_raw = prop.get("property_type") or "N/A"
            letter = html.escape(str(prop.get("property_letter", chr(65 + i))))

            meta_parts = [str(p_type_raw)]
            if prop.get("fair_rental_days") is not None:
                meta_parts.append(f"Rental Days: {prop['fair_rental_days']}")
            if prop.get("personal_use_days") is not None:
                meta_parts.append(f"Personal Days: {prop['personal_use_days']}")
            if prop.get("qualified_joint_venture"):
                meta_parts.append("QJV")
            meta_str = html.escape(" | ".join(meta_parts))

            rents = prop.get("rents_received")
            royalties = prop.get("royalties_received")
            expenses = prop.get("expenses") or {}

            vacant_notice = ""
            if (
                (rents is None or rents == 0)
                and (royalties is None or royalties == 0)
                and prop.get("total_expenses")
            ):
                vacant_notice = '<br><span class="notice-note">Note: No rents or royalties reported despite active expenses; confirm if vacant/unrented.</span>'

            if i > 0 and i % 2 == 0:
                html_content += '<div class="page-break"></div>'

            html_content += f"""
            <h2>Property {letter}: {addr} ({meta_str})</h2>
            <table>
                <thead>
                    <tr>
                        <th class="col-label">Category / Line Item</th>
                        <th class="col-prior">Prior Year Data</th>
                        <th class="col-input">Current Year Input</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td><strong>Line 3: Rents Received</strong>{vacant_notice}</td>
                        <td class="col-prior"><strong>{format_currency(rents)}</strong></td>
                        <td><input type="number" step="0.01" name="prop_{i}_rents" placeholder="0.00"></td>
                    </tr>
            """

            if royalties is not None or p_type_raw == "Royalties":
                html_content += f"""
                    <tr>
                        <td><strong>Line 4: Royalties Received</strong></td>
                        <td class="col-prior"><strong>{format_currency(royalties)}</strong></td>
                        <td><input type="number" step="0.01" name="prop_{i}_royalties" placeholder="0.00"></td>
                    </tr>
                """

            html_content += '<tr><td colspan="3" class="section-subhead">Standard Itemized Expenses</td></tr>'

            expense_fields = [
                ("advertising", "Line 5: Advertising"),
                ("auto_and_travel", "Line 6: Auto and Travel"),
                ("cleaning_and_maintenance", "Line 7: Cleaning and Maintenance"),
                ("commissions", "Line 8: Commissions"),
                ("insurance", "Line 9: Insurance"),
                ("legal_and_professional_fees", "Line 10: Legal &amp; Professional Fees"),
                ("management_fees", "Line 11: Management Fees"),
                ("mortgage_interest_paid_to_banks", "Line 12: Mortgage Interest (Banks)"),
                ("other_interest", "Line 13: Other Interest"),
                ("repairs", "Line 14: Repairs"),
                ("supplies", "Line 15: Supplies"),
                ("taxes", "Line 16: Taxes"),
                ("utilities", "Line 17: Utilities"),
                ("depreciation_or_depletion", "Line 18: Depreciation / Depletion"),
            ]

            for key, label in expense_fields:
                val = expenses.get(key)
                html_content += f"""
                    <tr>
                        <td>{label}</td>
                        <td class="col-prior">{format_currency(val)}</td>
                        <td><input type="number" step="0.01" name="prop_{i}_{key}" placeholder="0.00"></td>
                    </tr>
                """

            # Breakout of Other Expenses (Line 19)
            other_detail = expenses.get("other_expenses_detail") or []
            other_total = expenses.get("other_expenses_total")

            html_content += """
                    <tr><td colspan="3" class="section-subhead">Other Expenses Breakdown (Line 19)</td></tr>
            """

            if other_detail:
                for idx, item in enumerate(other_detail):
                    desc = html.escape(str(item.get("description", "Other Expense")))
                    amt = item.get("amount")
                    html_content += f"""
                        <tr>
                            <td style="padding-left: 20px;">{desc}</td>
                            <td class="col-prior">{format_currency(amt)}</td>
                            <td><input type="number" step="0.01" name="prop_{i}_other_{idx}" placeholder="0.00"></td>
                        </tr>
                    """
            elif other_total is not None:
                html_content += f"""
                    <tr>
                        <td>Line 19: Other Expenses Total</td>
                        <td class="col-prior">{format_currency(other_total)}</td>
                        <td><input type="number" step="0.01" name="prop_{i}_other_total" placeholder="0.00"></td>
                    </tr>
                """

            # Blank rows for client to add new categories
            for new_idx in range(2):
                html_content += f"""
                    <tr>
                        <td><input type="text" name="prop_{i}_new_other_desc_{new_idx}" placeholder="Add unlisted expense..."></td>
                        <td class="col-prior">-</td>
                        <td><input type="number" step="0.01" name="prop_{i}_new_other_val_{new_idx}" placeholder="0.00"></td>
                    </tr>
                """

            # Prior Year Summary Rows (Lines 20, 21, 22)
            tot_exp = prop.get("total_expenses")
            if tot_exp is not None:
                html_content += f"""
                    <tr class="summary-row">
                        <td>Line 20: Total Expenses</td>
                        <td class="col-prior">{format_currency(tot_exp)}</td>
                        <td class="col-prior">-</td>
                    </tr>
                """

            line21 = prop.get("income_or_loss_before_limitations")
            if line21 is not None:
                html_content += f"""
                    <tr class="summary-row">
                        <td>Line 21: Net Income / (Loss) Before Limits</td>
                        <td class="col-prior">{format_currency(line21)}</td>
                        <td class="col-prior">-</td>
                    </tr>
                """

            line22 = prop.get("deductible_rental_real_estate_loss_after_form_8582")
            if line22 is not None:
                html_content += f"""
                    <tr class="muted-row">
                        <td>Line 22: Deductible Loss (Form 8582)</td>
                        <td class="col-prior">{format_currency(line22)}</td>
                        <td class="col-prior">-</td>
                    </tr>
                """

            html_content += """
                </tbody>
            </table>
            """

    # -------------------------------------------------------------------------
    # SCHEDULE E PARTS II–V: K-1 ENTITIES, TRUSTS, REMICS & SUMMARY
    # -------------------------------------------------------------------------
    if has_sched_e_part2_to_5:
        if has_prior_section:
            html_content += '<div class="page-break"></div>'
        has_prior_section = True
        html_content += "<h1>Schedule E - Partnerships, S Corps, Trusts &amp; Summary (Parts II–V)</h1>"

        # Part II: Partnerships and S Corporations
        for i, ent in enumerate(k1_entities):
            ent = ent or {}
            e_letter = html.escape(str(ent.get("entity_letter") or chr(65 + i)))
            e_name = html.escape(str(ent.get("name") or f"Entity {e_letter}"))
            e_type_code = ent.get("entity_type")
            e_type_label = (
                "S Corporation"
                if e_type_code == "S"
                else "Partnership"
                if e_type_code == "P"
                else str(e_type_code or "K-1 Entity")
            )

            flags = [e_type_label]
            if ent.get("is_foreign_partnership"):
                flags.append("Foreign")
            if ent.get("basis_computation_required"):
                flags.append("Basis Req.")
            if ent.get("any_amount_not_at_risk"):
                flags.append("Not At-Risk")
            flags_str = html.escape(" | ".join(flags))

            html_content += f"""
            <h2>Part II ({e_letter}): {e_name} ({flags_str})</h2>
            <table>
                <thead>
                    <tr>
                        <th class="col-label">Schedule K-1 Line Item</th>
                        <th class="col-prior">Prior Year Data</th>
                        <th class="col-input">Current Year Input</th>
                    </tr>
                </thead>
                <tbody>
            """
            k1_fields = [
                ("passive_loss_allowed", "Line 28(g): Passive Loss Allowed (Form 8582)"),
                ("passive_income", "Line 28(h): Passive Income (Schedule K-1)"),
                ("nonpassive_loss_allowed", "Line 28(i): Nonpassive Loss Allowed (K-1)"),
                ("section_179_deduction", "Line 28(j): Section 179 Expense Deduction"),
                ("nonpassive_income", "Line 28(k): Nonpassive Income (Schedule K-1)"),
            ]
            for key, label in k1_fields:
                val = ent.get(key)
                html_content += f"""
                    <tr>
                        <td>{label}</td>
                        <td class="col-prior">{format_currency(val)}</td>
                        <td><input type="number" step="0.01" name="k1_{i}_{key}" placeholder="0.00"></td>
                    </tr>
                """
            html_content += "</tbody></table>"

        # Part III: Estates and Trusts
        for i, est in enumerate(trusts):
            est = est or {}
            t_letter = html.escape(str(est.get("entity_letter") or chr(65 + i)))
            t_name = html.escape(str(est.get("name") or f"Estate / Trust {t_letter}"))

            html_content += f"""
            <h2>Part III ({t_letter}): {t_name}</h2>
            <table>
                <thead>
                    <tr>
                        <th class="col-label">Estate / Trust Line Item</th>
                        <th class="col-prior">Prior Year Data</th>
                        <th class="col-input">Current Year Input</th>
                    </tr>
                </thead>
                <tbody>
            """
            trust_fields = [
                ("passive_deduction_or_loss_allowed", "Line 33(c): Passive Deduction / Loss Allowed"),
                ("passive_income", "Line 33(d): Passive Income (Schedule K-1)"),
                ("nonpassive_deduction_or_loss", "Line 33(e): Nonpassive Deduction / Loss"),
                ("other_nonpassive_income", "Line 33(f): Other Nonpassive Income"),
            ]
            for key, label in trust_fields:
                val = est.get(key)
                html_content += f"""
                    <tr>
                        <td>{label}</td>
                        <td class="col-prior">{format_currency(val)}</td>
                        <td><input type="number" step="0.01" name="trust_{i}_{key}" placeholder="0.00"></td>
                    </tr>
                """
            html_content += "</tbody></table>"

        # Part IV: REMICs
        for i, remic in enumerate(remics):
            remic = remic or {}
            r_name = html.escape(str(remic.get("name") or f"REMIC {i+1}"))

            html_content += f"""
            <h2>Part IV: {r_name}</h2>
            <table>
                <thead>
                    <tr>
                        <th class="col-label">REMIC Line Item</th>
                        <th class="col-prior">Prior Year Data</th>
                        <th class="col-input">Current Year Input</th>
                    </tr>
                </thead>
                <tbody>
            """
            remic_fields = [
                ("excess_inclusion", "Line 38(c): Excess Inclusion (Schedule Q, 2c)"),
                ("taxable_income_or_net_loss", "Line 38(d): Taxable Income / (Net Loss)"),
                ("income", "Line 38(e): Income (Schedule Q, 3b)"),
            ]
            for key, label in remic_fields:
                val = remic.get(key)
                html_content += f"""
                    <tr>
                        <td>{label}</td>
                        <td class="col-prior">{format_currency(val)}</td>
                        <td><input type="number" step="0.01" name="remic_{i}_{key}" placeholder="0.00"></td>
                    </tr>
                """
            html_content += "</tbody></table>"

        # Part V: Schedule E Summary
        summary_fields = [
            ("total_rental_real_estate_income_loss", "Line 26: Total Rental &amp; Royalty Income / (Loss)"),
            ("total_partnership_and_s_corp_income_loss", "Line 32: Total Partnership &amp; S Corp Income / (Loss)"),
            ("total_estate_and_trust_income_loss", "Line 37: Total Estate &amp; Trust Income / (Loss)"),
            ("total_remic_income_loss", "Line 39: Total REMIC Income / (Loss)"),
            ("net_farm_rental_income_loss", "Line 40: Net Farm Rental Income / (Loss) (Form 4835)"),
            ("total_schedule_e_income_loss", "Line 41: Total Schedule E Income / (Loss)"),
        ]
        visible_summary = [
            (k, lbl, schedule_e.get(k))
            for k, lbl in summary_fields
            if schedule_e.get(k) is not None or k == "total_schedule_e_income_loss"
        ]
        if visible_summary:
            html_content += """
            <h2>Part V: Schedule E Summary</h2>
            <table>
                <thead>
                    <tr>
                        <th class="col-label">Summary Line Item</th>
                        <th class="col-prior">Prior Year Data</th>
                        <th class="col-input">Notes</th>
                    </tr>
                </thead>
                <tbody>
            """
            for key, label, val in visible_summary:
                row_cls = ' class="summary-row"' if key == "total_schedule_e_income_loss" else ""
                html_content += f"""
                    <tr{row_cls}>
                        <td>{label}</td>
                        <td class="col-prior">{format_currency(val)}</td>
                        <td class="col-prior">-</td>
                    </tr>
                """
            html_content += "</tbody></table>"

    # -------------------------------------------------------------------------
    # SCHEDULE C: BUSINESSES
    # -------------------------------------------------------------------------
    if schedule_c_list:
        if has_prior_section:
            html_content += '<div class="page-break"></div>'
        html_content += "<h1>Schedule C - Profit or Loss From Business</h1>"

        for i, biz in enumerate(schedule_c_list):
            biz = biz or {}
            raw_b_name = (
                biz.get("business_name")
                or biz.get("principal_business_activity")
                or f"Business {i+1}"
            )
            b_name = html.escape(str(raw_b_name))
            b_code = html.escape(str(biz.get("business_code") or "N/A"))
            method = html.escape(str(biz.get("accounting_method") or "N/A"))
            expenses = biz.get("expenses") or {}

            html_content += f"""
            <h2>Business: {b_name} (Code: {b_code} | Method: {method})</h2>
            <table>
                <thead>
                    <tr>
                        <th class="col-label">Income &amp; Expenses</th>
                        <th class="col-prior">Prior Year Data</th>
                        <th class="col-input">Current Year Input</th>
                    </tr>
                </thead>
                <tbody>
            """

            income_fields = [
                ("gross_receipts_or_sales", "Line 1: Gross Receipts or Sales", "gross", True),
                ("returns_and_allowances", "Line 2: Returns and Allowances", "returns", False),
                ("cost_of_goods_sold", "Line 4: Cost of Goods Sold", "cogs", False),
                ("other_income", "Line 6: Other Income", "other_income", False),
                ("gross_income", "Line 7: Gross Income", "gross_income", True),
            ]
            for key, label, input_suffix, is_bold in income_fields:
                val = biz.get(key)
                if val is not None or key in ("gross_receipts_or_sales", "gross_income"):
                    lbl_html = f"<strong>{label}</strong>" if is_bold else label
                    val_html = f"<strong>{format_currency(val)}</strong>" if is_bold else format_currency(val)
                    html_content += f"""
                        <tr>
                            <td>{lbl_html}</td>
                            <td class="col-prior">{val_html}</td>
                            <td><input type="number" step="0.01" name="biz_{i}_{input_suffix}" placeholder="0.00"></td>
                        </tr>
                    """

            html_content += '<tr><td colspan="3" class="section-subhead">Itemized Standard Expenses</td></tr>'

            biz_expense_fields = [
                ("advertising", "Line 8: Advertising"),
                ("car_and_truck_expenses", "Line 9: Car &amp; Truck Expenses"),
                ("commissions_and_fees", "Line 10: Commissions &amp; Fees"),
                ("contract_labor", "Line 11: Contract Labor"),
                ("depletion", "Line 12: Depletion"),
                ("depreciation_and_sec_179", "Line 13: Depreciation &amp; Sec 179"),
                ("employee_benefit_programs", "Line 14: Employee Benefit Programs"),
                ("insurance_other_than_health", "Line 15: Insurance (Other than Health)"),
                ("interest_mortgage", "Line 16a: Mortgage Interest"),
                ("interest_other", "Line 16b: Other Interest"),
                ("legal_and_professional_services", "Line 17: Legal &amp; Professional Services"),
                ("office_expense", "Line 18: Office Expense"),
                ("pension_and_profit_sharing_plans", "Line 19: Pension &amp; Profit Sharing"),
                ("rent_vehicles_machinery", "Line 20a: Rent (Vehicles/Machinery)"),
                ("rent_other_business_property", "Line 20b: Rent (Other Property)"),
                ("repairs_and_maintenance", "Line 21: Repairs &amp; Maintenance"),
                ("supplies", "Line 22: Supplies"),
                ("taxes_and_licenses", "Line 23: Taxes &amp; Licenses"),
                ("travel", "Line 24a: Travel"),
                ("deductible_meals", "Line 24b: Deductible Meals"),
                ("utilities", "Line 25: Utilities"),
                ("wages", "Line 26: Wages"),
                ("energy_efficient_commercial_buildings_deduction", "Line 27a: Energy Efficient Buildings (Form 7205)"),
            ]

            for key, label in biz_expense_fields:
                val = expenses.get(key)
                html_content += f"""
                    <tr>
                        <td>{label}</td>
                        <td class="col-prior">{format_currency(val)}</td>
                        <td><input type="number" step="0.01" name="biz_{i}_{key}" placeholder="0.00"></td>
                    </tr>
                """

            # Breakout of Other Expenses (Part V / Line 27b)
            other_detail = expenses.get("other_expenses_detail") or []
            other_total = expenses.get("other_expenses_total")

            html_content += """
                    <tr><td colspan="3" class="section-subhead">Other Expenses Breakdown (Part V / Line 27b)</td></tr>
            """

            if other_detail:
                for idx, item in enumerate(other_detail):
                    desc = html.escape(str(item.get("description", "Other Expense")))
                    amt = item.get("amount")
                    html_content += f"""
                        <tr>
                            <td style="padding-left: 20px;">{desc}</td>
                            <td class="col-prior">{format_currency(amt)}</td>
                            <td><input type="number" step="0.01" name="biz_{i}_other_{idx}" placeholder="0.00"></td>
                        </tr>
                    """
            elif other_total is not None:
                html_content += f"""
                    <tr>
                        <td>Line 27b: Other Expenses Total</td>
                        <td class="col-prior">{format_currency(other_total)}</td>
                        <td><input type="number" step="0.01" name="biz_{i}_other_total" placeholder="0.00"></td>
                    </tr>
                """

            # Blank rows for client to add new categories
            for new_idx in range(2):
                html_content += f"""
                    <tr>
                        <td><input type="text" name="biz_{i}_new_other_desc_{new_idx}" placeholder="Add unlisted expense..."></td>
                        <td class="col-prior">-</td>
                        <td><input type="number" step="0.01" name="biz_{i}_new_other_val_{new_idx}" placeholder="0.00"></td>
                    </tr>
                """

            # Summary & Home Office Rows (Lines 28, 30, 31)
            tot_exp = biz.get("total_expenses")
            if tot_exp is not None:
                html_content += f"""
                    <tr class="summary-row">
                        <td>Line 28: Total Expenses</td>
                        <td class="col-prior">{format_currency(tot_exp)}</td>
                        <td class="col-prior">-</td>
                    </tr>
                """

            home_office = biz.get("expenses_for_business_use_of_home")
            if home_office is not None:
                html_content += f"""
                    <tr>
                        <td>Line 30: Business Use of Home</td>
                        <td class="col-prior">{format_currency(home_office)}</td>
                        <td><input type="number" step="0.01" name="biz_{i}_home_office" placeholder="0.00"></td>
                    </tr>
                """

            net_pl = biz.get("net_profit_or_loss")
            if net_pl is not None:
                html_content += f"""
                    <tr class="summary-row">
                        <td>Line 31: Net Profit or (Loss)</td>
                        <td class="col-prior">{format_currency(net_pl)}</td>
                        <td class="col-prior">-</td>
                    </tr>
                """

            html_content += """
                </tbody>
            </table>
            """

    html_content += """
</div>
</body>
</html>
"""

    if output_html_path == "-":
        # Write bytes directly to binary buffer to guarantee UTF-8 across operating systems and flush immediately
        sys.stdout.buffer.write(html_content.encode("utf-8"))
        sys.stdout.buffer.flush()
    else:
        with open(output_html_path, "w", encoding="utf-8") as f:
            f.write(html_content)
        sys.stderr.write(f"Successfully generated organizer: '{output_html_path}'\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Convert tax JSON extraction into an interactive client organizer."
    )
    parser.add_argument(
        "json_path",
        nargs="?",
        default="-",
        help="Path to input JSON file, or '-' / omit for stdin (default: -)",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="tax_organizer.html",
        help="Path for output HTML organizer (or '-' for stdout, default: tax_organizer.html)",
    )
    args = parser.parse_args()

    generate_html_organizer(args.json_path, args.output)