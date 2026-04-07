scanner:
	python scanner.py

scanner-once:
	python scanner.py --once

dashboard:
	uvicorn app:app --host 0.0.0.0 --port 8000 --reload

resolver:
	python resolver.py

all:
	python scanner.py &
	uvicorn app:app --host 0.0.0.0 --port 8000 &
