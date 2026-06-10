import logging
import random
from typing import Optional, List

from fastapi import BackgroundTasks
from sqlalchemy import select, delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import models
from app.db.session import async_session_factory
from app.schemas import BookCreate, BookRead
from app.services.bedrock_client import BedrockClient, BedrockOutcome, get_bedrock_client
from app.tracing import get_tracer
from app.config import settings

logger = logging.getLogger(__name__)


class BookService:
    def __init__(self, bedrock: Optional[BedrockClient] = None) -> None:
        self.bedrock = bedrock or get_bedrock_client()
        self.tracer = get_tracer()

    @staticmethod
    def _generate_isbn() -> str:
        return f"{random.randint(0, 9999999999999):013d}"

    async def get_by_title(self, session: AsyncSession, title: str) -> Optional[models.Book]:
        result = await session.execute(select(models.Book).where(models.Book.title.ilike(title)))
        return result.scalars().first()

    async def get_by_author(self, session: AsyncSession, author_last: str) -> List[models.Book]:
        stmt = select(models.Book).where(models.Book.author_last_name.ilike(author_last))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def get_by_isbn(self, session: AsyncSession, isbn: str) -> Optional[models.Book]:
        result = await session.execute(select(models.Book).where(models.Book.isbn == isbn))
        return result.scalars().first()

    async def _check_book_exists(self, session: AsyncSession, title: str, author_first: str, author_last: str) -> Optional[models.Book]:
        """Check if a book exists by title and author (case-insensitive). Replaces Bedrock existence check."""
        stmt = select(models.Book).where(
            models.Book.title.ilike(title) &
            models.Book.author_first_name.ilike(author_first) &
            models.Book.author_last_name.ilike(author_last)
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    async def create_book(
        self, session: AsyncSession, payload: BookCreate, background_tasks: Optional[BackgroundTasks] = None
    ) -> tuple[Optional[models.Book], BedrockOutcome, bool]:
        # Check if book already exists by title and author (replaces Bedrock existence check)
        existing = await self._check_book_exists(session, payload.title, payload.author_first_name, payload.author_last_name)
        if existing:
            logger.info("Book already exists in DB: '%s' by %s %s", payload.title, payload.author_first_name, payload.author_last_name)
            return existing, BedrockOutcome(exists=True, summary=existing.summary), False

        logger.info(
            "Book not in DB, generating summary via Bedrock: '%s' by %s %s",
            payload.title, payload.author_first_name, payload.author_last_name,
        )
        
        # Create book record immediately with null summary
        book = models.Book(
            isbn=self._generate_isbn(),
            title=payload.title,
            author_first_name=payload.author_first_name,
            author_last_name=payload.author_last_name,
            summary=None,  # Will be populated by background task
        )
        session.add(book)
        await session.commit()
        await session.refresh(book)
        logger.info("Created book isbn=%s title='%s' (summary pending)", book.isbn, book.title)
        
        # Schedule background task to generate summary
        if background_tasks:
            background_tasks.add_task(
                self._generate_summary_background,
                book.isbn, payload.title, payload.author_first_name, payload.author_last_name
            )
        
        return book, BedrockOutcome(exists=True, summary=None), True

    async def delete_by_isbn(self, session: AsyncSession, isbn: str) -> int:
        result = await session.execute(delete(models.Book).where(models.Book.isbn == isbn))
        await session.commit()
        count = result.rowcount or 0
        logger.info("Deleted %d book(s) with isbn=%s", count, isbn)
        return count

    async def _generate_summary_background(self, isbn: str, title: str, author_first: str, author_last: str) -> None:
        """Background task to generate and update book summary."""
        await self._async_generate_summary(isbn, title, author_first, author_last)

    async def _async_generate_summary(self, isbn: str, title: str, author_first: str, author_last: str) -> None:
        """Generate AI summary and update book record in database."""
        try:
            logger.info("Generating summary for book isbn=%s title='%s'", isbn, title)
            
            # Generate summary via Bedrock (only the summary part, not existence check)
            summary, _ = await self.bedrock.fetch_summary_or_suggestions(title, author_first, author_last, exists=True)
            
            if summary:
                # Update the book record with the generated summary
                async with async_session_factory() as session:
                    stmt = update(models.Book).where(models.Book.isbn == isbn).values(summary=summary)
                    await session.execute(stmt)
                    await session.commit()
                    logger.info("Updated summary for book isbn=%s", isbn)
            else:
                logger.warning("Failed to generate summary for book isbn=%s", isbn)
        except Exception:
            logger.error("Background summary generation failed for isbn=%s", isbn, exc_info=True)

