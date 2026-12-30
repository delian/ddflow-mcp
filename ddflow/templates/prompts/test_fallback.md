ddflow cannot give you a full test result here: {{ why }}.
Run the project's tests yourself{% if command %} (`{{ command }}`){% endif %}, without flooding your context:
- read and report only the failing test names, each with a one-line reason;
- to fix them, rerun only the failed tests;
- if the tests could not run, say so. Do not call it a pass.
{% if item %}Record the result with `ddflow gate record {{ item }} unit_tests --outcome passed|failed|unavailable` and the command, exit code or reason.{% endif %}
