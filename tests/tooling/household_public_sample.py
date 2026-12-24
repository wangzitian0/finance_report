"""An invented ledger in the syntax of the public one, with invented people."""

# Invented: the shapes of the public ledger, none of its content.
SAMPLE = """\
; a comment
2016/08/01 * Opening gift from Quillon Vance
  Assets:Wells Fargo:Checking  $5,000.00
  Income:Fundraising

2016/08/15 Quillon Vance
  Assets:Wells Fargo:Savings  $100
  Assets:Wells Fargo:Checking

2016/09/02 Wages Ottilie Brandt
  Expenses:Operating:Staff:Salary  $1,200.00
  Assets:Wells Fargo:Checking

2016/09/03 Ottilie Brandt bought lunch
  Expenses:Operating:Food  $40.00
  Liabilities:Reimbursement:Ottilie Brandt

2016/09/09 (1001) Pay back Ottilie Brandt
  ; note about Ottilie Brandt
  Liabilities:Reimbursement:Ottilie Brandt  $40.00
  Assets:Wells Fargo:Checking

2016/09/15 Deposit check
  Assets:Wells Fargo:Checking  $0.17
  Assets:Wells Fargo:Checking  $0.52
  Income:Other

2016/09/30 Bank
  Assets:Wells Fargo:Savings  $0.01
  Income:Bank Interest

2016/10/07 Perpetua Ngata donation
  Assets:Chase:Checking  $900.00
  Income:Website Donations

2016/10/08 Perpetua Ngata moving costs
  Expenses:Operating:Staff:Relocation  $300.00
  Expenses:Operating:Bank  $25.00
  Assets:Chase:Checking

2016/10/11 Cab Perpetua Ngata
  Expenses:Operating:Transportation:Ground  $12.50
  Assets:Chase:Checking

2016/10/12 Flight
  Expenses:Fundraising:Transportation:Air  $210.00
  Assets:Chase:Checking

2016/10/20 Cab Perpetua Ngata
  Expenses:Operating:Transportation:Ground  $-12.50
  Assets:Chase:Checking

2016/11/1 Moving banks
  Assets:Chase:Checking  $2,000.00
  Assets:Wells Fargo:Checking
"""
