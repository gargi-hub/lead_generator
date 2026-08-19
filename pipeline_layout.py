"""Names of the files and folders a campaign produces — the ONE place to
rename them.

Every tool in the pipeline imports from here (websitechk, verifier_gui,
email_extractor_gui), so the numbering can never drift apart again. The numbers
run 00 → 04 with no gaps, in the order the steps actually happen:

    <campaign>/
        00_Summary_Report.csv               stats for the run
        01_Cleaned_Input/                   cleanup output — ALL columns kept
            01_Cleaned_With_Emails.csv          processed now
            01_Cleaned_No_Emails.csv            parked (re-upload it any time)
            01_Excluded_Records.csv             gov / military / edu / research
            01_Review_Records.csv               eligible, but worth a look
        02_Active_Ready_For_Reoon/          SEND to Reoon
            active_ready_001.csv                from the verifier
            Extracted_Emails_Ready_For_Reoon.csv    from the email extractor
        03_Inactive_Ready_For_Reoon/        inactive, valid email
        04_Stores_Without_Email/            Active stores with no email

The email extractor adds NO folder and no numbered step: what it finds is
Reoon-ready, so it goes straight into 02 with the rest.

This module deliberately has no imports — it is just names.
"""

# ---- step 0: the report ---------------------------------------------------- #
SUMMARY_FILENAME          = "00_Summary_Report.csv"
SUMMARY_NO_EMAIL_FILENAME = "00_Summary_Report_No_Email.csv"

# ---- step 1: cleanup ------------------------------------------------------- #
# Its own folder (it used to be two loose files in the campaign root, which is
# why the numbering looked like it was missing an 01).
DIR_CLEANED                 = "01_Cleaned_Input"
CLEANED_WITH_EMAIL_FILENAME = "01_Cleaned_With_Emails.csv"
CLEANED_NO_EMAIL_FILENAME   = "01_Cleaned_No_Emails.csv"
# Government / military / education / research records, removed at cleanup so
# they can never reach a campaign — kept here rather than deleted.
EXCLUDED_FILENAME           = "01_Excluded_Records.csv"
# Rows that are still eligible but worth a glance (.org, name looks official).
REVIEW_FILENAME             = "01_Review_Records.csv"

# ---- steps 2-4: the deliverables ------------------------------------------- #
DIR_ACTIVE_READY   = "02_Active_Ready_For_Reoon"
DIR_INACTIVE_READY = "03_Inactive_Ready_For_Reoon"
DIR_NO_EMAIL       = "04_Stores_Without_Email"

# ---- the email extractor --------------------------------------------------- #
# It creates NO folder of its own. The addresses it finds are Reoon-ready, so
# they land in 02 next to the rest of the campaign, under one obvious name.
EXTRACTED_READY_FILENAME = "Extracted_Emails_Ready_For_Reoon.csv"
