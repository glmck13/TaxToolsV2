#!/usr/bin/env python3

import argparse
import sys
import warnings
from typing import List, Optional

# Suppress Google GenAI SDK warnings
warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", category=RuntimeWarning)
warnings.filterwarnings("ignore", module="google.*")

import pymupdf
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, model_validator

# =============================================================================
# PYDANTIC SCHEMA DEFINITIONS WITH SELF-HEALING VALIDATION
# =============================================================================


class OtherExpenseItem(BaseModel):
    description: str = Field(
        description="Description/line item name of the expense"
    )
    amount: float = Field(description="Expense amount")


class ScheduleCExpenses(BaseModel):
    advertising: Optional[float] = Field(None, description="Line 8: Advertising")
    car_and_truck_expenses: Optional[float] = Field(
        None, description="Line 9: Car and truck expenses"
    )
    commissions_and_fees: Optional[float] = Field(
        None, description="Line 10: Commissions and fees"
    )
    contract_labor: Optional[float] = Field(
        None, description="Line 11: Contract labor"
    )
    depletion: Optional[float] = Field(None, description="Line 12: Depletion")
    depreciation_and_sec_179: Optional[float] = Field(
        None, description="Line 13: Depreciation and section 179 expense"
    )
    employee_benefit_programs: Optional[float] = Field(
        None, description="Line 14: Employee benefit programs"
    )
    insurance_other_than_health: Optional[float] = Field(
        None, description="Line 15: Insurance (other than health)"
    )
    interest_mortgage: Optional[float] = Field(
        None, description="Line 16a: Mortgage interest paid to banks"
    )
    interest_other: Optional[float] = Field(
        None, description="Line 16b: Other interest"
    )
    legal_and_professional_services: Optional[float] = Field(
        None, description="Line 17: Legal and professional services"
    )
    office_expense: Optional[float] = Field(
        None, description="Line 18: Office expense"
    )
    pension_and_profit_sharing_plans: Optional[float] = Field(
        None, description="Line 19: Pension and profit-sharing plans"
    )
    rent_vehicles_machinery: Optional[float] = Field(
        None, description="Line 20a: Rent - Vehicles, machinery, equipment"
    )
    rent_other_business_property: Optional[float] = Field(
        None, description="Line 20b: Rent - Other business property"
    )
    repairs_and_maintenance: Optional[float] = Field(
        None, description="Line 21: Repairs and maintenance"
    )
    supplies: Optional[float] = Field(None, description="Line 22: Supplies")
    taxes_and_licenses: Optional[float] = Field(
        None, description="Line 23: Taxes and licenses"
    )
    travel: Optional[float] = Field(None, description="Line 24a: Travel")
    deductible_meals: Optional[float] = Field(
        None, description="Line 24b: Deductible meals"
    )
    utilities: Optional[float] = Field(None, description="Line 25: Utilities")
    wages: Optional[float] = Field(
        None, description="Line 26: Wages (less employment credits)"
    )
    energy_efficient_commercial_buildings_deduction: Optional[float] = Field(
        None,
        description="Line 27a: Energy efficient commercial buildings deduction (Form 7205)",
    )
    other_expenses_detail: List[OtherExpenseItem] = Field(
        default_factory=list,
        description="Line 27b / Part V (Lines 48): Itemized breakdown of other expenses",
    )
    other_expenses_total: Optional[float] = Field(
        None, description="Line 27b (and Part V Line 48): Total of other expenses"
    )


class ScheduleCCostOfGoodsSold(BaseModel):
    inventory_method: Optional[str] = Field(
        None,
        description="Line 33: Inventory valuation method ('Cost', 'Lower of cost or market', or 'Other')",
    )
    beginning_inventory: Optional[float] = Field(
        None, description="Line 35: Inventory at beginning of year"
    )
    purchases_less_personal_use: Optional[float] = Field(
        None, description="Line 36: Purchases less cost of items withdrawn for personal use"
    )
    cost_of_labor: Optional[float] = Field(
        None, description="Line 37: Cost of labor (excluding amounts paid to yourself)"
    )
    materials_and_supplies: Optional[float] = Field(
        None, description="Line 38: Materials and supplies"
    )
    other_costs: Optional[float] = Field(
        None, description="Line 39: Other costs"
    )
    ending_inventory: Optional[float] = Field(
        None, description="Line 41: Inventory at end of year"
    )
    cost_of_goods_sold_total: Optional[float] = Field(
        None, description="Line 42: Cost of goods sold (carries to Line 4)"
    )


class ScheduleCVehicleInfo(BaseModel):
    date_placed_in_service: Optional[str] = Field(
        None, description="Line 43: Date vehicle was placed in service for business purposes"
    )
    business_miles: Optional[int] = Field(
        None, description="Line 44a: Business miles driven during 2025"
    )
    commuting_miles: Optional[int] = Field(
        None, description="Line 44b: Commuting miles driven during 2025"
    )
    other_miles: Optional[int] = Field(
        None, description="Line 44c: Other miles driven during 2025"
    )


class ScheduleC(BaseModel):
    principal_business_activity: Optional[str] = Field(
        None, description="Line A: Principal business or profession, including product or service"
    )
    business_code: Optional[str] = Field(
        None,
        description="Line B: 6-digit Principal business code",
    )
    business_name: Optional[str] = Field(
        None, description="Line C: Business name (if no separate business name, leave null)"
    )
    business_address: Optional[str] = Field(
        None, description="Line E: Business street address, city, state, and ZIP"
    )
    accounting_method: Optional[str] = Field(
        None,
        description="Line F: Accounting method in human-readable text ('Cash', 'Accrual', or 'Other'). Do not use codes.",
    )
    material_participation: Optional[bool] = Field(
        None, description="Line G: True if 'Yes' checked for material participation, False if 'No'"
    )
    started_or_acquired_in_2025: Optional[bool] = Field(
        None, description="Line H: True if box is checked indicating business was started or acquired in 2025"
    )
    statutory_employee: Optional[bool] = Field(
        None, description="Line 1 checkbox: True if statutory employee box is checked"
    )

    gross_receipts_or_sales: Optional[float] = Field(
        None, description="Line 1: Gross receipts or sales"
    )
    returns_and_allowances: Optional[float] = Field(
        None, description="Line 2: Returns and allowances"
    )
    net_receipts: Optional[float] = Field(
        None, description="Line 3: Subtract line 2 from line 1"
    )
    cost_of_goods_sold: Optional[float] = Field(
        None, description="Line 4: Cost of goods sold (from Line 42)"
    )
    gross_profit: Optional[float] = Field(
        None, description="Line 5: Gross profit (subtract line 4 from line 3)"
    )
    other_income: Optional[float] = Field(
        None, description="Line 6: Other income, including federal and state gasoline or fuel tax credit or refund"
    )
    gross_income: Optional[float] = Field(
        None, description="Line 7: Gross income (add lines 5 and 6)"
    )

    expenses: Optional[ScheduleCExpenses] = Field(
        None,
        description="Part II: Itemized business expenses (Lines 8-27b)",
    )
    total_expenses: Optional[float] = Field(
        None, description="Line 28: Total expenses before expenses for business use of home"
    )
    expenses_for_business_use_of_home: Optional[float] = Field(
        None, description="Line 30: Expenses for business use of home (Form 8829 or simplified method)"
    )
    home_office_total_sqft: Optional[int] = Field(
        None, description="Line 30(a): Simplified method total square footage of home"
    )
    home_office_business_sqft: Optional[int] = Field(
        None, description="Line 30(b): Simplified method square footage of part of home used for business"
    )
    net_profit_or_loss: Optional[float] = Field(
        None, description="Line 31: Net profit or (loss)"
    )
    cost_of_goods_sold_detail: Optional[ScheduleCCostOfGoodsSold] = Field(
        None, description="Part III (Page 2): Cost of Goods Sold breakdown (Lines 33-42)"
    )
    vehicle_info: Optional[ScheduleCVehicleInfo] = Field(
        None, description="Part IV (Page 2): Information on Your Vehicle (Lines 43-47b)"
    )

    @model_validator(mode="after")
    def validate_schedule_c(self) -> "ScheduleC":
        """Generic accounting reconciliation for Schedule C."""
        # 1. Reconcile Part III COGS to Line 4 if Line 4 is blank
        if self.cost_of_goods_sold is None and self.cost_of_goods_sold_detail:
            if self.cost_of_goods_sold_detail.cost_of_goods_sold_total is not None:
                self.cost_of_goods_sold = self.cost_of_goods_sold_detail.cost_of_goods_sold_total

        # 2. Prevent hallucinated negative gross income / COGS when all top-level revenue inputs are empty
        has_any_revenue_input = any(
            v is not None
            for v in (
                self.gross_receipts_or_sales,
                self.returns_and_allowances,
                self.other_income,
            )
        )
        if not has_any_revenue_input:
            if self.gross_income is not None:
                if self.gross_income < 0 or (
                    self.total_expenses is not None
                    and abs(self.gross_income) == abs(self.total_expenses)
                ):
                    self.gross_income = None
            if self.cost_of_goods_sold is not None and self.cost_of_goods_sold < 0:
                self.cost_of_goods_sold = None

        # 3. Reconcile Part I intermediate totals (Lines 3, 5, 7) when components exist
        if self.gross_receipts_or_sales is not None:
            returns = self.returns_and_allowances or 0.0
            calc_line3 = self.gross_receipts_or_sales - returns
            if self.net_receipts is None or abs(self.net_receipts - calc_line3) > 1.0:
                self.net_receipts = calc_line3

        if self.net_receipts is not None:
            cogs = self.cost_of_goods_sold or 0.0
            calc_line5 = self.net_receipts - cogs
            if self.gross_profit is None or abs(self.gross_profit - calc_line5) > 1.0:
                self.gross_profit = calc_line5

        if self.gross_profit is not None or self.other_income is not None:
            gp = self.gross_profit or 0.0
            oi = self.other_income or 0.0
            calc_line7 = gp + oi
            if self.gross_income is None or abs(self.gross_income - calc_line7) > 1.0:
                self.gross_income = calc_line7

        # 4. Reconcile Other Expenses (Line 27b) from itemized Part V / Statement list
        if self.expenses:
            if self.expenses.other_expenses_detail:
                detail_sum = sum(item.amount for item in self.expenses.other_expenses_detail)
                if detail_sum != 0 and (
                    self.expenses.other_expenses_total is None
                    or abs(self.expenses.other_expenses_total - detail_sum) > 1.0
                ):
                    self.expenses.other_expenses_total = detail_sum

            exp_dict = self.expenses.model_dump()
            items = [
                v for k, v in exp_dict.items()
                if isinstance(v, (int, float)) and k != "other_expenses_detail"
            ]
            calc_total = sum(items) if items else None

            if calc_total is not None and calc_total > 0:
                if self.total_expenses is None or abs(self.total_expenses - calc_total) > 1.0:
                    self.total_expenses = calc_total

        # 5. Reconcile Line 31 Net Profit or (Loss)
        if (
            self.gross_income is not None
            or self.total_expenses is not None
            or self.expenses_for_business_use_of_home is not None
        ):
            gross = self.gross_income if self.gross_income is not None else 0.0
            tot_exp = self.total_expenses if self.total_expenses is not None else 0.0
            home_office = (
                self.expenses_for_business_use_of_home
                if self.expenses_for_business_use_of_home is not None
                else 0.0
            )
            calc_net = gross - tot_exp - home_office
            if self.net_profit_or_loss is None or abs(self.net_profit_or_loss - calc_net) > 1.0:
                self.net_profit_or_loss = calc_net

        return self


class RentalPropertyExpenses(BaseModel):
    advertising: Optional[float] = Field(None, description="Line 5: Advertising")
    auto_and_travel: Optional[float] = Field(
        None, description="Line 6: Auto and travel"
    )
    cleaning_and_maintenance: Optional[float] = Field(
        None, description="Line 7: Cleaning and maintenance"
    )
    commissions: Optional[float] = Field(None, description="Line 8: Commissions")
    insurance: Optional[float] = Field(None, description="Line 9: Insurance")
    legal_and_professional_fees: Optional[float] = Field(
        None, description="Line 10: Legal and other professional fees"
    )
    management_fees: Optional[float] = Field(
        None, description="Line 11: Management fees"
    )
    mortgage_interest_paid_to_banks: Optional[float] = Field(
        None, description="Line 12: Mortgage interest paid to banks"
    )
    other_interest: Optional[float] = Field(
        None, description="Line 13: Other interest"
    )
    repairs: Optional[float] = Field(None, description="Line 14: Repairs")
    supplies: Optional[float] = Field(None, description="Line 15: Supplies")
    taxes: Optional[float] = Field(None, description="Line 16: Taxes")
    utilities: Optional[float] = Field(None, description="Line 17: Utilities")
    depreciation_or_depletion: Optional[float] = Field(
        None, description="Line 18: Depreciation expense or depletion"
    )
    other_expenses_detail: List[OtherExpenseItem] = Field(
        default_factory=list,
        description="Line 19: Itemized breakdown of other expenses for this property",
    )
    other_expenses_total: Optional[float] = Field(
        None, description="Line 19: Total of other expenses"
    )


class RentalProperty(BaseModel):
    property_letter: str = Field(
        description="Property indicator on schedule (e.g., 'A', 'B', 'C')"
    )
    property_address: Optional[str] = Field(
        None, description="Line 1a: Physical street address"
    )
    property_type: Optional[str] = Field(
        None,
        description="Line 1b: Property type description. Map numeric codes 1-8 into full text (1='Single Family Residence', 2='Multi-Family Residence', 3='Vacation/Short-Term Rental', 4='Commercial', 5='Land', 6='Royalties', 7='Self-Rental', 8='Other').",
    )
    fair_rental_days: Optional[int] = Field(
        None, description="Line 2: Number of fair rental days during the tax year"
    )
    personal_use_days: Optional[int] = Field(
        None, description="Line 2: Number of personal use days during the tax year"
    )
    qualified_joint_venture: Optional[bool] = Field(
        None, description="Line 2 QJV: True if Qualified Joint Venture box is checked"
    )
    rents_received: Optional[float] = Field(
        None, description="Line 3: Rents received"
    )
    royalties_received: Optional[float] = Field(
        None, description="Line 4: Royalties received"
    )
    expenses: Optional[RentalPropertyExpenses] = Field(
        None,
        description="Itemized expenses for this property (Lines 5-19)",
    )
    total_expenses: Optional[float] = Field(
        None, description="Line 20: Total expenses (add lines 5 through 19)"
    )
    income_or_loss_before_limitations: Optional[float] = Field(
        None,
        description="Line 21: Subtract line 20 from line 3 (rents) and line 4 (royalties). Raw property net income or (loss) before Form 8582 passive loss limits.",
    )
    deductible_rental_real_estate_loss_after_form_8582: Optional[float] = Field(
        None,
        description="Line 22: Deductible rental real estate loss after limitation, if any, on Form 8582 (only populated when Line 21 shows a rental real estate loss).",
    )

    @model_validator(mode="after")
    def validate_totals(self) -> "RentalProperty":
        """Reconciles total_expenses and Line 21 raw income/loss while preserving Form 8582 Line 22."""
        if self.expenses:
            if self.expenses.other_expenses_detail:
                detail_sum = sum(item.amount for item in self.expenses.other_expenses_detail)
                if detail_sum != 0 and (
                    self.expenses.other_expenses_total is None
                    or abs(self.expenses.other_expenses_total - detail_sum) > 1.0
                ):
                    self.expenses.other_expenses_total = detail_sum

            expense_dict = self.expenses.model_dump()
            line_items = [
                v
                for k, v in expense_dict.items()
                if isinstance(v, (int, float)) and k != "other_expenses_detail"
            ]
            calculated_total = sum(line_items)

            if calculated_total > 0 and (
                self.total_expenses is None
                or abs(self.total_expenses - calculated_total) > 1.0
            ):
                self.total_expenses = calculated_total

        if (
            self.rents_received is not None
            or self.royalties_received is not None
            or self.total_expenses is not None
        ):
            gross = (self.rents_received or 0.0) + (self.royalties_received or 0.0)
            tot_exp = self.total_expenses or 0.0
            calc_line21 = gross - tot_exp
            if (
                self.income_or_loss_before_limitations is None
                or abs(self.income_or_loss_before_limitations - calc_line21) > 1.0
            ):
                self.income_or_loss_before_limitations = calc_line21

        # Line 22 applies strictly to rental real estate losses; clear if Line 21 is positive income
        if (
            self.income_or_loss_before_limitations is not None
            and self.income_or_loss_before_limitations > 0
        ):
            self.deductible_rental_real_estate_loss_after_form_8582 = None

        return self


class PartnershipOrSCorp(BaseModel):
    entity_letter: str = Field(
        description="Row indicator on Part II Line 28 (e.g., 'A', 'B', 'C', 'D')"
    )
    name: Optional[str] = Field(
        None, description="Line 28(a): Name of partnership or S corporation"
    )
    entity_type: Optional[str] = Field(
        None,
        description="Line 28(b): 'P' for partnership or 'S' for S corporation",
    )
    is_foreign_partnership: Optional[bool] = Field(
        None, description="Line 28(c): True if foreign partnership box is checked"
    )
    basis_computation_required: Optional[bool] = Field(
        None, description="Line 28(e): True if basis computation checkbox is marked"
    )
    any_amount_not_at_risk: Optional[bool] = Field(
        None, description="Line 28(f): True if not-at-risk checkbox is marked"
    )
    passive_loss_allowed: Optional[float] = Field(
        None, description="Line 28(g): Passive loss allowed (from Form 8582)"
    )
    passive_income: Optional[float] = Field(
        None, description="Line 28(h): Passive income from Schedule K-1"
    )
    nonpassive_loss_allowed: Optional[float] = Field(
        None, description="Line 28(i): Nonpassive loss allowed (see Schedule K-1)"
    )
    section_179_deduction: Optional[float] = Field(
        None, description="Line 28(j): Section 179 expense deduction from Form 4562"
    )
    nonpassive_income: Optional[float] = Field(
        None, description="Line 28(k): Nonpassive income from Schedule K-1"
    )


class EstateOrTrust(BaseModel):
    entity_letter: str = Field(
        description="Row indicator on Part III Line 33 (e.g., 'A', 'B')"
    )
    name: Optional[str] = Field(
        None, description="Line 33(a): Name of estate or trust"
    )
    passive_deduction_or_loss_allowed: Optional[float] = Field(
        None, description="Line 33(c): Passive deduction or loss allowed (Form 8582)"
    )
    passive_income: Optional[float] = Field(
        None, description="Line 33(d): Passive income from Schedule K-1"
    )
    nonpassive_deduction_or_loss: Optional[float] = Field(
        None, description="Line 33(e): Nonpassive deduction or loss from Schedule K-1"
    )
    other_nonpassive_income: Optional[float] = Field(
        None, description="Line 33(f): Other nonpassive income from Schedule K-1"
    )


class RemicResidual(BaseModel):
    name: Optional[str] = Field(
        None, description="Line 38(a): Name of REMIC"
    )
    excess_inclusion: Optional[float] = Field(
        None, description="Line 38(c): Excess inclusion from Schedules Q, line 2c"
    )
    taxable_income_or_net_loss: Optional[float] = Field(
        None, description="Line 38(d): Taxable income (net loss) from Schedules Q, line 1b"
    )
    income: Optional[float] = Field(
        None, description="Line 38(e): Income from Schedules Q, line 3b"
    )


class ScheduleE(BaseModel):
    # Part I: Rental Real Estate and Royalties
    rental_properties: List[RentalProperty] = Field(
        default_factory=list, description="Properties listed under Part I (Lines 1-22)"
    )
    total_rents_all_properties: Optional[float] = Field(
        None, description="Line 23a: Total of all amounts reported on line 3 for all rental properties"
    )
    total_royalties_all_properties: Optional[float] = Field(
        None, description="Line 23b: Total of all amounts reported on line 4 for all royalty properties"
    )
    total_mortgage_interest_all_properties: Optional[float] = Field(
        None, description="Line 23c: Total of all amounts reported on line 12 for all properties"
    )
    total_depreciation_all_properties: Optional[float] = Field(
        None, description="Line 23d: Total of all amounts reported on line 18 for all properties"
    )
    total_expenses_all_properties: Optional[float] = Field(
        None, description="Line 23e: Total of all amounts reported on line 20 for all properties"
    )
    part1_total_income: Optional[float] = Field(
        None, description="Line 24: Income - Add positive amounts shown on line 21"
    )
    part1_total_losses: Optional[float] = Field(
        None, description="Line 25: Losses - Add royalty losses from line 21 and rental real estate losses from line 22"
    )
    total_rental_real_estate_income_loss: Optional[float] = Field(
        None, description="Line 26: Total rental real estate and royalty income or (loss). Combine lines 24 and 25"
    )

    # Part II: Partnerships and S Corporations
    part2_prior_year_unallowed_loss_or_ure: Optional[bool] = Field(
        None, description="Line 27: True if 'Yes' checked for prior year unallowed loss or unreimbursed partnership expenses"
    )
    partnerships_and_s_corps: List[PartnershipOrSCorp] = Field(
        default_factory=list,
        description="Entities listed under Part II Line 28 (Partnerships and S Corporations)",
    )
    total_partnership_and_s_corp_income_loss: Optional[float] = Field(
        None, description="Line 32: Total partnership and S corporation income or (loss). Combine lines 30 and 31"
    )

    # Part III: Estates and Trusts
    estates_and_trusts: List[EstateOrTrust] = Field(
        default_factory=list,
        description="Entities listed under Part III Line 33 (Estates and Trusts)",
    )
    total_estate_and_trust_income_loss: Optional[float] = Field(
        None, description="Line 37: Total estate and trust income or (loss). Combine lines 35 and 36"
    )

    # Part IV: REMICs
    remics: List[RemicResidual] = Field(
        default_factory=list,
        description="Entities listed under Part IV Line 38 (REMICs - Residual)",
    )
    total_remic_income_loss: Optional[float] = Field(
        None, description="Line 39: Combine columns (d) and (e) of Line 38"
    )

    # Part V: Summary & Reconciliations
    net_farm_rental_income_loss: Optional[float] = Field(
        None, description="Line 40: Net farm rental income or (loss) from Form 4835"
    )
    total_schedule_e_income_loss: Optional[float] = Field(
        None,
        description="Line 41: Total income or (loss). Combine lines 26, 32, 37, 39, and 40 (carries to Form 1040 Schedule 1, line 5)",
    )
    farming_and_fishing_income_reconciliation: Optional[float] = Field(
        None, description="Line 42: Reconciliation of farming and fishing income"
    )
    real_estate_professional_income_loss: Optional[float] = Field(
        None, description="Line 43: Reconciliation for real estate professionals"
    )


class ClientTaxReturnSummary(BaseModel):
    schedule_c_businesses: List[ScheduleC] = Field(
        default_factory=list, description="List of Schedule C businesses"
    )
    schedule_e: Optional[ScheduleE] = Field(
        None, description="Schedule E summary covering Parts I through V"
    )


# =============================================================================
# EXECUTION ROUTINE
# =============================================================================


def extract_tax_data(pdf_path: str):
    try:
        if pdf_path == "-":
            pdf_bytes = sys.stdin.buffer.read()
        else:
            with open(pdf_path, "rb") as f:
                pdf_bytes = f.read()
    except Exception as e:
        sys.stderr.write(f"Error reading input PDF stream/file '{pdf_path}': {e}\n")
        sys.exit(1)

    if not pdf_bytes:
        sys.stderr.write("No PDF stream received (no Schedule C/E pages matched). Skipping extraction.\n")
        sys.exit(0)

    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        if doc.page_count == 0:
            sys.stderr.write("PDF stream contains 0 pages. Skipping Gemini API call.\n")
            doc.close()
            sys.stdout.buffer.write(b"{}\n")
            sys.stdout.buffer.flush()
            sys.exit(0)
        doc.close()
    except Exception as e:
        sys.stderr.write(f"Invalid PDF stream received: {e}\n")
        sys.exit(1)

    client = genai.Client()
    pdf_part = types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")

    prompt = """
    Extract all financial data from the attached 2025 IRS Schedule C (Pages 1–2) and Schedule E (Pages 1–2, Parts I–V) PDF pages into the requested JSON schema.

    Extraction Rules:
    1. Redacted PII & Tax Year: All forms are for the 2025 tax year. Top taxpayer name, SSN, and EIN fields have been intentionally redacted—process all pages normally.
    2. Overflow Statements & Supporting Forms: Merge ProConnect/Lacerte continuation pages and overflow statements (e.g., "See Stm 1", "Statement 2") into the parent business, property, or K-1 entity rather than creating duplicates. If supporting forms (Forms 8829, 4562, 8582, or 4835) are attached, use them only to verify the corresponding Schedule C/E lines.
    3. Column Alignment & Empty Cells: ProConnect forms use dense multi-column grids (e.g., Schedule C left/right expense columns; Schedule E Part I property columns A–C and Part II columns g–k). Match every value strictly to its own row label and column header. Leave unpopulated fields and blank placeholder rows/columns as null—never shift adjacent or summary values into empty cells.
    4. Numbers, Signs & Itemization: Never extract form line numbers or section codes as dollar amounts. Extract parenthesized losses like "(1,200.)" as negative floats on net/summary lines (Lines 21, 22, 25, 26, 31, 32, 37, 39, 40, 41), while keeping expense lines positive. For itemized "Other Expenses", pair each exact description with its amount strictly within its own entity.
    """

    source_label = "stdin stream" if pdf_path == "-" else f"file '{pdf_path}'"
    sys.stderr.write(f"Processing {source_label} via Gemini API (gemini-3.8-flash)...\n")

    try:
        response = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=[pdf_part, prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ClientTaxReturnSummary,
                thinking_config=types.ThinkingConfig(thinking_level="MEDIUM"),
                seed=42,  # Enforces deterministic model decoding across identical requests
            ),
        )

        if not response.text:
            sys.stderr.write("Gemini API returned an empty response.\n")
            sys.exit(1)

        summary = ClientTaxReturnSummary.model_validate_json(response.text)

        # Strip unpopulated placeholder columns/rows across Schedule E parts
        if summary.schedule_e:
            if summary.schedule_e.rental_properties:
                summary.schedule_e.rental_properties = [
                    prop
                    for prop in summary.schedule_e.rental_properties
                    if any([
                        prop.property_address is not None,
                        prop.rents_received is not None,
                        prop.royalties_received is not None,
                        prop.total_expenses is not None,
                        prop.expenses and prop.expenses.other_expenses_total is not None,
                        bool(prop.expenses and prop.expenses.other_expenses_detail),
                    ])
                ]

            if summary.schedule_e.partnerships_and_s_corps:
                summary.schedule_e.partnerships_and_s_corps = [
                    ent
                    for ent in summary.schedule_e.partnerships_and_s_corps
                    if any([
                        ent.name is not None,
                        ent.passive_loss_allowed is not None,
                        ent.passive_income is not None,
                        ent.nonpassive_loss_allowed is not None,
                        ent.section_179_deduction is not None,
                        ent.nonpassive_income is not None,
                    ])
                ]

            if summary.schedule_e.estates_and_trusts:
                summary.schedule_e.estates_and_trusts = [
                    est
                    for est in summary.schedule_e.estates_and_trusts
                    if any([
                        est.name is not None,
                        est.passive_deduction_or_loss_allowed is not None,
                        est.passive_income is not None,
                        est.nonpassive_deduction_or_loss is not None,
                        est.other_nonpassive_income is not None,
                    ])
                ]

            if summary.schedule_e.remics:
                summary.schedule_e.remics = [
                    remic
                    for remic in summary.schedule_e.remics
                    if any([
                        remic.name is not None,
                        remic.excess_inclusion is not None,
                        remic.taxable_income_or_net_loss is not None,
                        remic.income is not None,
                    ])
                ]

        json_bytes = summary.model_dump_json(indent=2).encode("utf-8") + b"\n"
        sys.stdout.buffer.write(json_bytes)
        sys.stdout.buffer.flush()

        sys.stderr.write("Extraction successful, filtered, and validated.\n")

    except Exception as e:
        sys.stderr.write(f"\n[Execution / Validation Error]: {e}\n")
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Extract structured JSON from sanitized tax PDF using Gemini."
    )
    parser.add_argument(
        "pdf_path",
        nargs="?",
        default="sanitized_schedules.pdf",
        help="Path to sanitized PDF (or '-' for stdin, default: sanitized_schedules.pdf)",
    )
    args = parser.parse_args()

    extract_tax_data(args.pdf_path)
