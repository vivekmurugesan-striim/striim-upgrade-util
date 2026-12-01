VERSION := $(shell python3 -c "import striim_upgrader; print(striim_upgrader.__version__)")
NAME := striim-upgrade-tool-$(VERSION)

.PHONY: test dist clean

test:
	python3 -m unittest discover -s tests -b

# portable (GNU/BSD tar): stage a clean copy, then archive it
dist: test
	rm -rf dist && mkdir -p dist/$(NAME)
	cp -R striim_upgrade.py striim_upgrader config docs tests README.md Makefile dist/$(NAME)/
	find dist -name __pycache__ -prune -exec rm -rf {} +
	tar -czf dist/$(NAME).tar.gz -C dist $(NAME)
	rm -rf dist/$(NAME)
	@echo built dist/$(NAME).tar.gz

clean:
	rm -rf dist; find . -name __pycache__ -prune -exec rm -rf {} +
