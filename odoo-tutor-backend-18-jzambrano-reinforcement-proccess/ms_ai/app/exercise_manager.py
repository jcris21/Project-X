import json
import logging
from typing import Any, Dict, List, Optional

from .models import Exercise, ExerciseStep
from .vectordb import get_chroma_client

logger = logging.getLogger(__name__)


class ExerciseManager:
    """
    Manages structured exercises with step-by-step tracking
    """

    def __init__(self):
        self.collection_name = "exercises_structured"
        self._collection = None

    def _get_or_create_collection(self):
        """Gets or creates the structured exercises collection from ChromaDB"""
        if self._collection is None:
            try:
                client = get_chroma_client()
                try:
                    self._collection = client.get_collection(name=self.collection_name)
                    logger.debug(
                        f"✅ Collection '{self.collection_name}' found in Cloud"
                    )
                except Exception as e:
                    logger.debug(f"Collection not found, creating: {e}")
                    self._collection = client.create_collection(
                        name=self.collection_name, metadata={"hnsw:space": "cosine"}
                    )
                    logger.info(
                        f"✅ Collection '{self.collection_name}' created in Cloud"
                    )
            except Exception as e:
                logger.error(f"Error getting collection from Cloud: {e}")
                raise
        return self._collection

    def save_exercise(self, exercise: Exercise) -> str:
        """
        Saves a complete structured exercise to ChromaDB

        Args:
            exercise: Exercise object with steps

        Returns:
            exercise_id
        """
        try:
            collection = self._get_or_create_collection()

            # Store full exercise as document for semantic search
            exercise_doc = json.dumps(exercise.model_dump(), indent=2)

            metadata = {
                "exercise_id": exercise.exercise_id,
                "module": exercise.module,
                "goal": exercise.goal,
                "odoo_version": exercise.odoo_version,
                "step_count": len(exercise.steps),
                "created_at": exercise.created_at,
            }

            collection.add(
                ids=[exercise.exercise_id],
                documents=[exercise_doc],
                metadatas=[metadata],
            )

            logger.info(
                f"✅ Exercise saved: {exercise.exercise_id} with {len(exercise.steps)} steps"
            )
            return exercise.exercise_id

        except Exception as e:
            logger.error(f"❌ Error saving exercise: {e}")
            raise

    def get_exercise(self, exercise_id: str) -> Optional[Exercise]:
        """
        Retrieves a complete exercise with all steps

        Args:
            exercise_id: Exercise ID to retrieve

        Returns:
            Exercise object or None
        """
        try:
            collection = self._get_or_create_collection()

            results = collection.get(
                ids=[exercise_id],
                include=["documents", "metadatas"],
            )

            if not results["documents"]:
                logger.warning(f"Exercise not found: {exercise_id}")
                return None

            exercise_data = json.loads(results["documents"][0])
            return Exercise(**exercise_data)

        except Exception as e:
            logger.error(f"❌ Error retrieving exercise: {e}")
            return None

    def get_exercise_step(
        self, exercise_id: str, step_order: int
    ) -> Optional[ExerciseStep]:
        """
        Get a specific step from an exercise by order number (1-based index)

        Args:
            exercise_id: Exercise ID (e.g., "ex-create-quotation")
            step_order: Step order (1, 2, 3, etc.)

        Returns:
            ExerciseStep or None if not found
        """
        try:
            logger.info(f"🔍 Getting step {step_order} from exercise {exercise_id}")

            exercise = self.get_exercise(exercise_id)

            if not exercise:
                logger.warning(f"❌ Exercise not found: {exercise_id}")
                return None

            # Step order is 1-based, list is 0-based
            step_index = step_order - 1

            if step_index < 0 or step_index >= len(exercise.steps):
                logger.warning(
                    f"❌ Step {step_order} out of range. "
                    f"Exercise has {len(exercise.steps)} steps"
                )
                return None

            step = exercise.steps[step_index]
            logger.info(f"✅ Found step: {step.step_id}")

            return step

        except Exception as e:
            logger.error(f"❌ Error getting exercise step: {e}", exc_info=True)
            return None

    def find_step_by_id(self, exercise_id: str, step_id: str) -> Optional[ExerciseStep]:
        """
        Finds a specific step by its step_id

        Args:
            exercise_id: Exercise ID
            step_id: Step ID (e.g., "ex-create-quotation_step-001")

        Returns:
            ExerciseStep object or None
        """
        try:
            exercise = self.get_exercise(exercise_id)
            if not exercise:
                return None

            for step in exercise.steps:
                if step.step_id == step_id:
                    return step

            logger.warning(f"Step {step_id} not found in exercise {exercise_id}")
            return None

        except Exception as e:
            logger.error(f"❌ Error finding step: {e}")
            return None

    def search_exercises(self, query: str, n_results: int = 5) -> List[Dict[str, Any]]:
        """
        Semantic search over exercises
        """
        try:
            logger.info(f"🔍 Searching exercises for query: '{query}'")

            collection = self._get_or_create_collection()

            results = collection.query(
                query_texts=[query],
                n_results=n_results,
                include=["metadatas", "documents", "distances"],
            )

            exercises = []

            if not results["metadatas"] or len(results["metadatas"]) == 0:
                logger.warning(f"⚠️ No results found for query: {query}")
                return []

            for metadata, document, distance in zip(
                results["metadatas"][0],
                results["documents"][0],
                results["distances"][0],
            ):
                similarity_score = 1 - distance

                logger.debug(
                    f"Found exercise: {metadata.get('exercise_id')}, "
                    f"similarity: {similarity_score:.3f}"
                )

                exercises.append(
                    {
                        "exercise_id": metadata.get("exercise_id"),
                        "module": metadata.get("module"),
                        "goal": metadata.get("goal"),
                        "step_count": metadata.get("step_count"),
                        "similarity_score": similarity_score,
                    }
                )

            logger.info(f"✅ Found {len(exercises)} exercises")
            return exercises

        except Exception as e:
            logger.error(f"❌ Error searching exercises: {e}", exc_info=True)
            return []

    def reset_cache(self):
        """Reset internal caches"""
        self._collection = None


# Global instance
exercise_manager = ExerciseManager()
