from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from demos.orm.auth import DEMO_PASSWORD, STAFF_EMAIL, hash_password
from demos.orm.models import Project, Task, TaskStatus, User


def _account(name: str, email: str) -> User:
    return User(name=name, email=email, password_hash=hash_password(DEMO_PASSWORD))


async def seed(session: AsyncSession) -> None:
    has_users = await session.scalar(select(User.id).limit(1)) is not None
    if await session.scalar(select(User.id).where(User.email == STAFF_EMAIL)) is None:
        session.add(_account("Read-only Staff", STAFF_EMAIL))
    if has_users:
        await session.commit()
        return
    ada = _account("Ada Lovelace", "ada@example.com")
    linus = _account("Linus Torvalds", "linus@example.com")
    grace = _account("Grace Hopper", "grace@example.com")
    website = Project(
        name="Website",
        description="Marketing site",
        settings={
            "repository": "https://example.com/org/website",
            "visibility": "public",
            "notifications": {"enabled": True, "channel": "#website"},
        },
        members=[ada, grace],
    )
    kernel = Project(
        name="Kernel",
        description="Core engine",
        settings={
            "repository": "https://example.com/org/kernel",
            "visibility": "internal",
            "notifications": {"enabled": True, "channel": "#kernel"},
        },
        members=[linus, ada],
    )
    session.add_all(
        [
            Task(
                title="Design homepage",
                project=website,
                assignee=ada,
                due_date=date(2026, 10, 1),
                labels=["design", "launch"],
                checklist=[
                    {"title": "Draft wireframes", "done": True},
                    {"title": "Review responsive layout", "done": False},
                ],
            ),
            Task(
                title="Write copy",
                project=website,
                assignee=grace,
                status=TaskStatus.doing,
                labels=["content"],
                checklist=[{"title": "Hero section", "done": True}],
            ),
            Task(title="Set up analytics", project=website, priority=5, labels=["tracking"]),
            Task(
                title="Fix scheduler bug",
                project=kernel,
                assignee=linus,
                status=TaskStatus.done,
                priority=1,
                labels=["bug", "scheduler"],
            ),
            Task(title="Add async IO", project=kernel, assignee=ada, due_date=date(2026, 11, 15)),
            Task(title="Benchmark release", project=kernel, status=TaskStatus.todo),
        ]
    )
    await session.commit()
