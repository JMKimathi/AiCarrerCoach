# Real student-query evaluation data

Use `student_queries_eval.template.csv` as the header template for a **local, private** evaluation file named `student_queries_eval.csv`. The pipeline reads eligible rows from that file when it exists. The local file is ignored by Git and is not a training set.

Only include a query when the student agreed to its use for evaluation, it has been de-identified, and a human reviewer has selected the expected pathway/resource. Set `consent_confirmed`, `deidentified`, and `human_reviewed` to `true` for eligible rows. Keep each original question's meaning while removing names, email addresses, phone numbers, student IDs, precise locations, and other personal details. Do not include CVs, grades, health information, or other sensitive records.

`expected_resource_id` must match a resource ID present in `ml/data/processed/chunks.json`, such as `synthetic_health-clinical`. Store the private CSV only on a protected local device; do not commit or upload it. If consent, de-identification, or human relevance review has not happened, leave the row out. An empty template produces no real-student metric.

This file is used only for retrieval evaluation. It does not train the career matcher or the retriever. Report the real-query sample count with its ranking metrics, and do not claim career-fit accuracy or employment outcomes from retrieval ranking.
