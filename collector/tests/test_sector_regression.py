"""Labelled subject-classifier regression set (120 titles across 20 sectors)."""

from __future__ import annotations

import pytest
from taxonomy import SECTOR_LABELS, classify_sector

LABELLED: list[tuple[str, str]] = [
    # IT & Telecom
    ("Supply of laptop computers for district offices", "IT & Telecom"),
    ("Procurement of servers and storage arrays", "IT & Telecom"),
    ("Installation of network switches and routers", "IT & Telecom"),
    ("Enterprise resource planning software licences", "IT & Telecom"),
    ("Development of a web portal for complaints", "IT & Telecom"),
    ("Mobile app development for citizen services", "IT & Telecom"),
    # Construction & Works
    ("Construction of a boundary wall", "Construction & Works"),
    ("Civil works for the new office building", "Construction & Works"),
    ("Renovation of school building", "Construction & Works"),
    ("Rehabilitation of roads in the district", "Construction & Works"),
    ("Construction of bridges and culverts", "Construction & Works"),
    ("Construction of plaza and towers", "Construction & Works"),
    # Energy & Power
    ("Supply of diesel generators", "Energy & Power"),
    ("Solar power plant installation", "Energy & Power"),
    ("Installation of transformers and electrical works", "Energy & Power"),
    ("Procurement of wind turbines", "Energy & Power"),
    ("Petroleum products supply", "Energy & Power"),
    ("Upgrade of electricity grid", "Energy & Power"),
    # Water & Sanitation
    ("Water supply scheme for the village", "Water & Sanitation"),
    ("Sewerage and drainage improvement", "Water & Sanitation"),
    ("Irrigation canal lining", "Water & Sanitation"),
    ("Installation of tube well for water supply", "Water & Sanitation"),
    ("Sanitation services in district", "Water & Sanitation"),
    ("Water treatment plant", "Water & Sanitation"),
    # Health & Medical
    ("Supply of medicines for hospitals", "Health & Medical"),
    ("Laboratory equipment for diagnostic centre", "Health & Medical"),
    ("Supply of ambulances", "Health & Medical"),
    ("Vaccination campaign for children", "Health & Medical"),
    ("Surgical instruments supply", "Health & Medical"),
    ("Dental equipment purchase", "Health & Medical"),
    # Education & Training
    ("Supply of school textbooks", "Education & Training"),
    ("Printing of curriculum books for colleges", "Education & Training"),
    ("Scholarships for university students", "Education & Training"),
    ("Vocational training equipment", "Education & Training"),
    ("Supply of classroom furniture for schools", "Education & Training"),
    ("College library books procurement", "Education & Training"),
    # Transport & Vehicles
    ("Supply of vehicle tyres for transport pool", "Transport & Vehicles"),
    ("Repair and maintenance of buses", "Transport & Vehicles"),
    ("Supply of trucks", "Transport & Vehicles"),
    ("Aviation fuel supply", "Transport & Vehicles"),
    ("Procurement of motorcycles", "Transport & Vehicles"),
    ("Fleet maintenance services", "Transport & Vehicles"),
    # Agriculture & Livestock
    ("Fertilizer and seed procurement", "Agriculture & Livestock"),
    ("Supply of pesticides", "Agriculture & Livestock"),
    ("Livestock vaccination services", "Agriculture & Livestock"),
    ("Veterinary equipment", "Agriculture & Livestock"),
    ("Fisheries development programme", "Agriculture & Livestock"),
    ("Dairy farming equipment", "Agriculture & Livestock"),
    # Defence & Security
    ("Supply of ammunition", "Defence & Security"),
    ("Procurement of weapons", "Defence & Security"),
    ("Military engineering services", "Defence & Security"),
    ("Supply of police ammunition", "Defence & Security"),
    ("Defence consultancy study", "Defence & Security"),
    ("Military base security guards", "Defence & Security"),
    # Consulting & Professional Services
    ("Consultancy services for feasibility study", "Consulting & Professional Services"),
    ("Design and research study", "Consulting & Professional Services"),
    ("Third party audit services", "Consulting & Professional Services"),
    ("Surveys and feasibility assessment", "Consulting & Professional Services"),
    ("Technical consulting for project", "Consulting & Professional Services"),
    ("Legal consultancy services", "Consulting & Professional Services"),
    # Office Supplies & Furniture
    ("Supply of office furniture and chairs", "Office Supplies & Furniture"),
    ("Procurement of stationery and printing paper", "Office Supplies & Furniture"),
    ("Printer toner cartridges supply", "Office Supplies & Furniture"),
    ("Supply of office tables and cupboards", "Office Supplies & Furniture"),
    ("Furniture for government offices", "Office Supplies & Furniture"),
    ("Chairs procurement", "Office Supplies & Furniture"),
    # Machinery & Equipment
    ("Procurement of heavy machinery", "Machinery & Equipment"),
    ("Supply of industrial pumps", "Machinery & Equipment"),
    ("Procurement of machine tools", "Machinery & Equipment"),
    ("Supply of agricultural machinery", "Machinery & Equipment"),
    ("Supply of hand tools", "Machinery & Equipment"),
    ("Procurement of pumps and machinery", "Machinery & Equipment"),
    # Food & Catering
    ("Catering services for the training centre", "Food & Catering"),
    ("Supply of food rations", "Food & Catering"),
    ("Meals for training participants", "Food & Catering"),
    ("Kitchen equipment supply", "Food & Catering"),
    ("Grocery supply for office", "Food & Catering"),
    ("Food catering contract", "Food & Catering"),
    # Textiles & Uniforms
    ("Supply of uniform cloth", "Textiles & Uniforms"),
    ("Textile fabric supply", "Textiles & Uniforms"),
    ("Garments procurement", "Textiles & Uniforms"),
    ("Uniform supply for staff", "Textiles & Uniforms"),
    ("Cloth and fabric procurement", "Textiles & Uniforms"),
    ("Garment manufacturing services", "Textiles & Uniforms"),
    # Media & Advertising
    ("Advocacy and communication campaign", "Media & Advertising"),
    ("Media buying and advertisement campaign", "Media & Advertising"),
    ("Publicity and branding services", "Media & Advertising"),
    ("Advertising campaign for ministry", "Media & Advertising"),
    ("Media coverage contract", "Media & Advertising"),
    ("Advocacy campaign services", "Media & Advertising"),
    # Real Estate & Facilities
    ("Rental of office accommodation", "Real Estate & Facilities"),
    ("Lease of office premises", "Real Estate & Facilities"),
    ("Hostel accommodation rent", "Real Estate & Facilities"),
    ("Property lease services", "Real Estate & Facilities"),
    ("Office rental contract", "Real Estate & Facilities"),
    ("Accommodation hiring", "Real Estate & Facilities"),
    # Financial Services
    ("Insurance services for staff", "Financial Services"),
    ("Banking services contract", "Financial Services"),
    ("Financial advisory services", "Financial Services"),
    ("Provision of loans", "Financial Services"),
    ("Loan services", "Financial Services"),
    ("Banking and insurance services", "Financial Services"),
    # Environment & Climate
    ("Environment impact assessment", "Environment & Climate"),
    ("Climate change adaptation program", "Environment & Climate"),
    ("Wildlife conservation project", "Environment & Climate"),
    ("Forestry development services", "Environment & Climate"),
    ("Environment conservation programme", "Environment & Climate"),
    ("Climate resilience study", "Environment & Climate"),
    # Mining & Minerals
    ("Mining lease survey and geological study", "Mining & Minerals"),
    ("Supply of mineral ore", "Mining & Minerals"),
    ("Geological mapping services", "Mining & Minerals"),
    ("Mine development", "Mining & Minerals"),
    ("Mining equipment supply", "Mining & Minerals"),
    ("Mineral exploration", "Mining & Minerals"),
    # Other (low confidence / unknown subject)
    ("Quarterly progress meeting minutes", "Other"),
    ("Miscellaneous works", "Other"),
    ("Event management services", "Other"),
    ("Photography services", "Other"),
    ("Travel arrangements", "Other"),
    ("Translation services", "Other"),
]


def test_regression_set_is_large_and_covers_every_sector() -> None:
    assert len(LABELLED) >= 100
    assert {label for _, label in LABELLED} == set(SECTOR_LABELS)


@pytest.mark.parametrize(("title", "expected"), LABELLED)
def test_labelled_title_classification(title: str, expected: str) -> None:
    assert classify_sector(title=title).label == expected


def test_buyer_is_never_the_main_signal() -> None:
    result = classify_sector(
        title="Annual maintenance of printers and scanners",
        description="For the university education department.",
    )
    assert result.label == "IT & Telecom"


def test_security_guard_tender_by_university_is_not_education() -> None:
    result = classify_sector(
        title="Provision of security guards",
        description="For a university campus.",
    )
    assert result.label != "Education & Training"
